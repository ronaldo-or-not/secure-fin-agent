"""fin-service API.

    uv run uvicorn fin_service.main:app --app-dir services/fin_service --port 8100

에러 처리 원칙
- 입력 검증 실패(422), 한도 초과(422): 사용자 오류 → 알림 없음
  (금액 상한·날짜 범위도 여기서 막는다. 사용자 입력만으로 critical 알림이 나면 장애 대응을 마음대로
   깨울 수 있는 서비스 거부 경로가 된다)
- 환율 없음(503): 운영 이슈 → warning 알림
- 그 밖의 예외(500): 장애 → critical 알림 (Agent가 처리할 대상)
"""
from __future__ import annotations

import logging
import time
import traceback
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from fin_service import tax
from fin_service.alerts import scrub, send_alert
from fin_service.config import SERVICE_NAME, SERVICE_VERSION, Settings
from fin_service.fx import FxRates, FxRateUnavailable
from fin_service.logging_utils import ACCOUNT_DIGITS, RECENT_LOGS, log_event
from fin_service.transfer import LimitExceeded, TransferService


def _account_digits(value: str) -> str:
    # 알림 마스킹(mask_text)이 계좌로 인식하는 범위와 같아야 마스킹 누락이 없다
    if sum(c.isdigit() for c in value) not in ACCOUNT_DIGITS:
        raise ValueError("계좌번호는 숫자 10~14자리여야 합니다")
    return value


MAX_WON = 10**12  # 1조 원. 이체 한도와 별개로 계산 정밀도(Decimal 28자리)를 넉넉히 지키는 입력 상한
Won = Annotated[int, Field(gt=0, le=MAX_WON, description="원 단위 금액")]
# \d 는 전각 숫자(１２３) 같은 유니코드 숫자도 받는다 → ASCII 숫자만 허용
Account = Annotated[str, StringConstraints(pattern=r"^[0-9]{2,6}-[0-9]{2,6}-[0-9]{2,8}$"),
                    AfterValidator(_account_digits)]
BankCode = Annotated[str, StringConstraints(pattern=r"^[0-9]{3}$")]
FISCAL_YEARS = range(2000, 2101)


class StrictIn(BaseModel):
    # 정의하지 않은 필드(예: 예전의 customer_tier)를 조용히 무시하지 않고 거절한다
    model_config = ConfigDict(extra="forbid")


class SupplyIn(StrictIn):
    supply_amount: Won


class TotalIn(StrictIn):
    total_amount: Won


class PaymentIn(StrictIn):
    payment_amount: Won
    personal_service: bool = Field(
        default=True, description="인적 용역을 계속·반복 공급한 소득 여부 (True면 소액부징수 미적용, 시행령 제149조의3)")


class TransferIn(StrictIn):
    from_account: Account
    to_account: Account
    to_bank: BankCode
    amount: Won


class OverseasIn(StrictIn):
    from_account: Account
    amount_krw: Won
    currency: Literal["USD", "JPY"] = "USD"


AlertSender = Callable[[dict[str, Any]], None]


def create_app(settings: Settings | None = None, fx: FxRates | None = None,
               clock: Callable[[], datetime] | None = None,
               alert_sender: AlertSender | None = None) -> FastAPI:
    settings = settings or Settings()
    fx = fx or FxRates(settings.fx_rates_path, settings.fx_min_sources, settings.fx_max_deviation,
                      settings.fx_rate_bounds)
    service = TransferService(settings, fx, clock) if clock else TransferService(settings, fx)
    alert = alert_sender or (lambda payload: send_alert(payload, settings.alert_webhook_url))

    app = FastAPI(title=SERVICE_NAME, version=SERVICE_VERSION)
    app.state.transfers = service

    def raise_alert(request: Request, exc: Exception, severity: str) -> None:
        # 마스킹을 먼저 하고 자른다. 먼저 자르면 경계에 걸린 계좌번호 조각이 패턴에 안 맞아 평문으로 나간다
        payload = scrub({
            "service": SERVICE_NAME,
            "version": SERVICE_VERSION,
            "severity": severity,
            "trace_id": request.state.trace_id,
            "endpoint": f"{request.method} {request.url.path}",
            "error_type": type(exc).__name__,
            "message": str(exc),
            "traceback": "".join(traceback.format_exception(exc)),
            "recent_logs": list(RECENT_LOGS)[-20:],
            "occurred_at": datetime.now(UTC).isoformat(),
        })
        payload["message"] = payload["message"][:500]
        payload["traceback"] = payload["traceback"][-4000:]
        alert(payload)

    @app.middleware("http")
    async def trace_and_alert(request: Request, call_next):
        request.state.trace_id = uuid.uuid4().hex[:12]
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 — 처리되지 않은 예외는 전부 장애로 알림
            log_event("unhandled_error", level=logging.ERROR, trace_id=request.state.trace_id,
                      path=request.url.path, error_type=type(exc).__name__)
            raise_alert(request, exc, "critical")
            response = JSONResponse(status_code=500,
                                    content={"error": "internal_error", "trace_id": request.state.trace_id})
        log_event("request", trace_id=request.state.trace_id, method=request.method, path=request.url.path,
                  status=response.status_code, latency_ms=round((time.perf_counter() - start) * 1000, 1))
        response.headers["X-Trace-Id"] = request.state.trace_id
        return response

    @app.exception_handler(LimitExceeded)
    async def on_limit(request: Request, exc: LimitExceeded):
        return JSONResponse(status_code=422, content={"error": "limit_exceeded", "message": str(exc)})

    @app.exception_handler(FxRateUnavailable)
    async def on_fx(request: Request, exc: FxRateUnavailable):
        raise_alert(request, exc, "warning")
        return JSONResponse(status_code=503, content={"error": "fx_rate_unavailable", "message": str(exc)})

    @app.get("/health")
    def health():
        return {"status": "ok", "service": SERVICE_NAME, "version": SERVICE_VERSION}

    @app.post("/tax/vat")
    def vat(body: SupplyIn):
        return tax.vat_from_supply(body.supply_amount)

    @app.post("/tax/vat/from-total")
    def vat_from_total(body: TotalIn):
        return tax.vat_from_total(body.total_amount)

    @app.post("/tax/withholding/business")
    def withholding(body: PaymentIn):
        return tax.business_income_withholding(body.payment_amount, body.personal_service)

    @app.get("/tax/corporate/filing-deadline")
    def filing_deadline(fiscal_year_end: date):
        if fiscal_year_end.year not in FISCAL_YEARS:
            raise HTTPException(422, f"사업연도 종료일은 {FISCAL_YEARS.start}~{FISCAL_YEARS.stop - 1}년만 지원")
        return {"fiscal_year_end": fiscal_year_end,
                "deadline": tax.corporate_tax_filing_deadline(fiscal_year_end)}

    @app.post("/transfers")
    def transfer(body: TransferIn):
        return service.transfer(body.from_account, body.to_account, body.to_bank, body.amount)

    @app.post("/transfers/overseas")
    def overseas(body: OverseasIn):
        return service.overseas(body.from_account, body.amount_krw, body.currency)

    return app


app = create_app()

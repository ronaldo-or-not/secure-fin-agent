"""이체: 1회·1일 한도, 수수료, 해외송금.

하루의 기준은 한국 시간(KST)이다. 시각은 clock으로 주입받아 테스트에서 바꿀 수 있다.
상태(일별 누적액, 월별 타행 이체 횟수)는 데모용으로 메모리에 둔다 (프로세스 1개 기준).

- 한도·횟수는 계좌번호 '숫자만'을 키로 센다. 하이픈 위치만 다른 같은 계좌가 한도를 따로 쓰지 않게 한다.
- 한도 확인과 누적을 잠금 안에서 한 번에 한다 (동시 요청이 둘 다 '아직 한도 안'으로 판단하는 것 방지).
  여러 프로세스로 띄우면 이 잠금으로는 부족하다 (DB 행 잠금이나 Redis 원자 연산 필요).
- 고객 등급은 요청 값이 아니라 서버 쪽 정보(settings.premium_accounts)로 정한다.
- 금액이 양수인지는 API 경계(main.py)에서 검증한다. 서비스는 API를 통해서만 호출된다는 전제다.
"""
from __future__ import annotations

import threading
import unicodedata
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from fin_service.config import OUR_BANK_CODE, Settings
from fin_service.fx import FxRates
from fin_service.logging_utils import log_event, mask_account
from fin_service.money import floor_minor

KST = ZoneInfo("Asia/Seoul")


class LimitExceeded(Exception):
    """이체 한도 초과. 사용자 오류이므로 장애 알림 대상이 아니다."""


@dataclass(frozen=True)
class TransferResult:
    transfer_id: str
    amount: int
    fee: int
    daily_total: int


@dataclass(frozen=True)
class OverseasResult:
    transfer_id: str
    amount_krw: int
    currency: str
    rate: str
    unit: int
    foreign_amount: str
    fee: int
    sources_used: int


def _utc_now() -> datetime:
    return datetime.now(UTC)


def account_key(account: str) -> str:
    """한도 집계용 계좌 식별자: 유니코드 정규화(전각 → 반각) 후 ASCII 숫자만 남긴다."""
    return "".join(c for c in unicodedata.normalize("NFKC", account) if c in "0123456789")


class TransferService:
    def __init__(self, settings: Settings, fx: FxRates, clock: Callable[[], datetime] = _utc_now):
        self.settings = settings
        self.fx = fx
        self.clock = clock
        self._daily_total: dict[tuple[str, date], int] = defaultdict(int)
        self._monthly_interbank: dict[tuple[str, str], int] = defaultdict(int)
        self._lock = threading.Lock()

    def customer_tier(self, account: str) -> str:
        return "premium" if account_key(account) in self.settings.premium_accounts else "standard"

    def _today_kst(self) -> date:
        return self.clock().astimezone(KST).date()

    def _check_limits(self, account: str, amount: int, today: date) -> None:
        if amount > self.settings.per_transfer_limit:
            raise LimitExceeded(f"1회 이체 한도 초과: {amount:,}원 > {self.settings.per_transfer_limit:,}원")
        used = self._daily_total[(account_key(account), today)]
        if used + amount > self.settings.daily_transfer_limit:
            raise LimitExceeded(
                f"1일 이체 한도 초과: 오늘 {used:,}원 + {amount:,}원 > {self.settings.daily_transfer_limit:,}원"
            )

    def interbank_fee(self, to_bank: str, customer_tier: str, used_this_month: int) -> int:
        if to_bank == OUR_BANK_CODE:
            return 0
        if customer_tier == "premium" or used_this_month < self.settings.free_interbank_per_month:
            return 0
        return self.settings.interbank_fee

    def transfer(self, from_account: str, to_account: str, to_bank: str, amount: int) -> TransferResult:
        today = self._today_kst()
        key = account_key(from_account)
        with self._lock:
            self._check_limits(from_account, amount, today)
            month_key = (key, today.strftime("%Y-%m"))
            fee = self.interbank_fee(to_bank, self.customer_tier(from_account), self._monthly_interbank[month_key])
            if to_bank != OUR_BANK_CODE:
                self._monthly_interbank[month_key] += 1
            self._daily_total[(key, today)] += amount
            daily_total = self._daily_total[(key, today)]

        result = TransferResult(uuid.uuid4().hex[:12], amount, fee, daily_total)
        log_event("transfer_completed", transfer_id=result.transfer_id,
                  from_account=mask_account(from_account), to_account=mask_account(to_account),
                  to_bank=to_bank, amount=amount, fee=fee)
        return result

    def overseas(self, from_account: str, amount_krw: int, currency: str = "USD") -> OverseasResult:
        today = self._today_kst()
        # 한도 초과 요청은 환율을 조회하기 전에 거절한다 (환율 장애 중에 사용자 오류가 운영 알림을 만들지 않도록)
        self._check_limits(from_account, amount_krw, today)
        quote = self.fx.quote(currency)
        foreign = floor_minor(Decimal(amount_krw) / quote.rate * quote.unit, quote.decimals)
        with self._lock:
            self._check_limits(from_account, amount_krw, today)  # 환율 조회 사이에 다른 이체가 누적됐을 수 있음
            self._daily_total[(account_key(from_account), today)] += amount_krw

        result = OverseasResult(uuid.uuid4().hex[:12], amount_krw, currency, str(quote.rate), quote.unit,
                                str(foreign), self.settings.overseas_fee, quote.sources_used)
        log_event("overseas_completed", transfer_id=result.transfer_id,
                  from_account=mask_account(from_account), amount_krw=amount_krw, currency=currency,
                  rate=str(quote.rate), unit=quote.unit, sources_used=quote.sources_used,
                  foreign_amount=str(foreign))
        return result

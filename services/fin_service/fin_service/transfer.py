"""이체: 1회·1일 한도, 수수료, 해외송금.

하루의 기준은 한국 시간(KST)이다. 시각은 clock으로 주입받아 테스트에서 바꿀 수 있다.
상태(일별 누적액, 월별 타행 이체 횟수)는 데모용으로 메모리에 둔다.
"""
from __future__ import annotations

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


class TransferService:
    def __init__(self, settings: Settings, fx: FxRates, clock: Callable[[], datetime] = _utc_now):
        self.settings = settings
        self.fx = fx
        self.clock = clock
        self._daily_total: dict[tuple[str, date], int] = defaultdict(int)
        self._monthly_interbank: dict[tuple[str, str], int] = defaultdict(int)

    def _today_kst(self) -> date:
        return self.clock().astimezone(KST).date()

    def _check_limits(self, account: str, amount: int, today: date) -> None:
        if amount > self.settings.per_transfer_limit:
            raise LimitExceeded(f"1회 이체 한도 초과: {amount:,}원 > {self.settings.per_transfer_limit:,}원")
        used = self._daily_total[(account, today)]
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

    def transfer(self, from_account: str, to_account: str, to_bank: str, amount: int,
                 customer_tier: str = "standard") -> TransferResult:
        today = self._today_kst()
        self._check_limits(from_account, amount, today)

        month_key = (from_account, today.strftime("%Y-%m"))
        fee = self.interbank_fee(to_bank, customer_tier, self._monthly_interbank[month_key])
        if to_bank != OUR_BANK_CODE:
            self._monthly_interbank[month_key] += 1
        self._daily_total[(from_account, today)] += amount

        result = TransferResult(uuid.uuid4().hex[:12], amount, fee, self._daily_total[(from_account, today)])
        log_event("transfer_completed", transfer_id=result.transfer_id,
                  from_account=mask_account(from_account), to_account=mask_account(to_account),
                  to_bank=to_bank, amount=amount, fee=fee)
        return result

    def overseas(self, from_account: str, amount_krw: int, currency: str = "USD") -> OverseasResult:
        today = self._today_kst()
        quote = self.fx.quote(currency)
        self._check_limits(from_account, amount_krw, today)
        foreign = floor_minor(Decimal(amount_krw) / quote.rate * quote.unit, quote.decimals)
        self._daily_total[(from_account, today)] += amount_krw

        result = OverseasResult(uuid.uuid4().hex[:12], amount_krw, currency, str(quote.rate), quote.unit,
                                str(foreign), self.settings.overseas_fee, quote.sources_used)
        log_event("overseas_completed", transfer_id=result.transfer_id,
                  from_account=mask_account(from_account), amount_krw=amount_krw, currency=currency,
                  rate=str(quote.rate), unit=quote.unit, sources_used=quote.sources_used,
                  foreign_amount=str(foreign))
        return result

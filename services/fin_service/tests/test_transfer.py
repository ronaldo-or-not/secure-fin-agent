from datetime import UTC, datetime

import pytest
from conftest import jpy, usd

from fin_service.config import OUR_BANK_CODE, Settings
from fin_service.fx import FxRateUnavailable
from fin_service.transfer import LimitExceeded, TransferService

A = "110-123-456789"
B = "220-456-789012"
OTHER_BANK = "004"


def test_same_bank_is_free(service):
    assert service.transfer(A, B, OUR_BANK_CODE, 10_000).fee == 0


def test_interbank_free_quota_then_fee(service):
    fees = [service.transfer(A, B, OTHER_BANK, 10_000).fee for _ in range(6)]
    assert fees == [0, 0, 0, 0, 0, 500]


def test_same_bank_transfers_do_not_use_free_quota(service):
    for _ in range(10):
        service.transfer(A, B, OUR_BANK_CODE, 1_000)
    assert service.transfer(A, B, OTHER_BANK, 1_000).fee == 0


def test_premium_always_free(fx_file, clock):
    # 등급은 서버 쪽 정보로 정한다 (요청 본문으로 받지 않음)
    service = TransferService(Settings(premium_accounts=frozenset({"110123456789"})), fx_file(usd("1385.20")), clock)
    fees = [service.transfer(A, B, OTHER_BANK, 10_000).fee for _ in range(8)]
    assert set(fees) == {0}


def test_free_quota_resets_next_month(service, clock):
    for _ in range(5):
        service.transfer(A, B, OTHER_BANK, 1_000)
    clock.now = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)  # 12/1 00:00 KST
    assert service.transfer(A, B, OTHER_BANK, 1_000).fee == 0


def test_per_transfer_limit_exact_amount_allowed(service):
    assert service.transfer(A, B, OUR_BANK_CODE, 5_000_000).amount == 5_000_000


def test_per_transfer_limit_exceeded(service):
    with pytest.raises(LimitExceeded, match="1회"):
        service.transfer(A, B, OUR_BANK_CODE, 5_000_001)


def test_daily_limit_exact_total_allowed(service):
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    assert service.transfer(A, B, OUR_BANK_CODE, 5_000_000).daily_total == 10_000_000


def test_daily_limit_exceeded(service):
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    with pytest.raises(LimitExceeded, match="1일"):
        service.transfer(A, B, OUR_BANK_CODE, 1)


def test_rejected_transfer_does_not_count(service):
    with pytest.raises(LimitExceeded):
        service.transfer(A, B, OUR_BANK_CODE, 6_000_000)
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    assert service.transfer(A, B, OUR_BANK_CODE, 5_000_000).daily_total == 10_000_000


def test_daily_limit_is_per_account(service):
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    assert service.transfer(B, A, OUR_BANK_CODE, 5_000_000).daily_total == 5_000_000


def test_daily_limit_resets_at_kst_midnight(service, clock):
    clock.now = datetime(2026, 11, 25, 14, 59, tzinfo=UTC)  # 11/25 23:59 KST
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    clock.now = datetime(2026, 11, 25, 15, 0, tzinfo=UTC)   # 11/26 00:00 KST (UTC로는 아직 25일)
    assert service.transfer(A, B, OUR_BANK_CODE, 5_000_000).daily_total == 5_000_000


def test_daily_limit_not_reset_at_utc_midnight(service, clock):
    clock.now = datetime(2026, 11, 25, 23, 59, tzinfo=UTC)  # 11/26 08:59 KST
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    clock.now = datetime(2026, 11, 26, 0, 1, tzinfo=UTC)    # 11/26 09:01 KST (같은 날)
    with pytest.raises(LimitExceeded, match="1일"):
        service.transfer(A, B, OUR_BANK_CODE, 1)


# ── 해외송금 ───────────────────────────────────────────────

def test_overseas_conversion(service):
    r = service.overseas(A, 1_385_200)
    assert (r.foreign_amount, r.rate, r.fee) == ("1000.00", "1385.20", 5_000)


def test_overseas_truncates_cents(service):
    assert service.overseas(A, 1_000_000).foreign_amount == "721.91"  # 721.9174...


def test_overseas_exact_cent_boundary(fx_file, clock):
    # 정확히 나누어떨어지는 금액은 float로 계산하면 0.01 적게 나오는 경우가 많다 (환율 1,300원에서 약 48%).
    # 100,022 / 1,300 = 76.94 (정확) → float 계산 시 76.93999… → 절사 76.93
    from fin_service.config import Settings
    svc = TransferService(Settings(), fx_file(usd("1300.00")), clock)
    assert svc.overseas(A, 100_022).foreign_amount == "76.94"
    assert svc.overseas(A, 39).foreign_amount == "0.03"


def test_overseas_counts_toward_daily_limit(service):
    service.overseas(A, 5_000_000)
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    with pytest.raises(LimitExceeded, match="1일"):
        service.overseas(A, 1)


@pytest.mark.parametrize("data", [
    usd(".", ".", "1385.20"),       # FRED 휴일 표기 "." → 유효 출처 1곳
    usd(None, "", "1385.20"),
    usd("0", "-1", "1385.20"),
    usd("abc", "NaN", "1385.20"),
    {"USD": {"unit": 1, "sources": {}}},  # 출처 목록이 비어 있음
    {},
])
def test_overseas_invalid_rate(fx_file, clock, data):
    from fin_service.config import Settings
    svc = TransferService(Settings(), fx_file(data), clock)
    with pytest.raises(FxRateUnavailable):
        svc.overseas(A, 10_000)


def test_overseas_invalid_rate_does_not_count(fx_file, clock):
    from fin_service.config import Settings
    svc = TransferService(Settings(), fx_file(usd(".", ".", "1385.20")), clock)
    with pytest.raises(FxRateUnavailable):
        svc.overseas(A, 5_000_000)
    svc.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    assert svc.transfer(A, B, OUR_BANK_CODE, 5_000_000).daily_total == 10_000_000


# ── 여러 기관 환율의 중간값 ─────────

def _svc(fx_file, clock, data):
    from fin_service.config import Settings
    return TransferService(Settings(), fx_file(data), clock)


def test_median_of_three_sources(fx_file, clock):
    assert _svc(fx_file, clock, usd("1384.00", "1390.00", "1385.20")).overseas(A, 10_000).rate == "1385.20"


def test_median_of_two_sources_is_average(fx_file, clock):
    assert _svc(fx_file, clock, jpy("934.10", "933.80")).overseas(A, 10_000, "JPY").rate == "933.95"


def test_outlier_source_does_not_move_median(fx_file, clock):
    # 한 기관이 터무니없는 값을 줘도 세 곳 중앙값은 흔들리지 않는다
    assert _svc(fx_file, clock, usd("1385.20", "1386.00", "13.85")).overseas(A, 10_000).rate == "1385.20"


def test_missing_source_is_excluded_not_zero(fx_file, clock):
    # 세 곳 중 한 곳 누락 → 나머지 두 곳의 평균 1385.60. 0으로 채우면 median(0, 1385.20, 1386.00) = 1385.20이 됨
    r = _svc(fx_file, clock, usd(".", "1385.20", "1386.00")).overseas(A, 10_000)
    assert (r.rate, r.sources_used) == ("1385.60", 2)


def test_single_valid_source_is_rejected(fx_file, clock):
    # 엔화 두 곳 중 한 곳 누락: 유효 출처 1곳뿐이면 송금 차단.
    # 누락을 0으로 채우면 중간값 = (0 + 934.10) / 2 = 467.05원, 시세의 절반이 에러 없이 적용된다.
    svc = _svc(fx_file, clock, jpy(".", "934.10"))
    with pytest.raises(FxRateUnavailable, match="유효한 환율 출처 1곳"):
        svc.overseas(A, 100_000, "JPY")


def test_jpy_uses_100_yen_unit_and_whole_yen(fx_file, clock):
    r = _svc(fx_file, clock, jpy("934.10", "933.80")).overseas(A, 100_000, "JPY")
    # 100,000 / 933.95 * 100 = 10,707.24… → 엔 미만 절사
    assert (r.unit, r.foreign_amount) == (100, "10707")

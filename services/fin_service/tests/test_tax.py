from datetime import date
from decimal import Decimal

import pytest

from fin_service.money import floor_cents, floor_unit, floor_won
from fin_service.tax import (
    business_income_withholding,
    corporate_tax_filing_deadline,
    vat_from_supply,
    vat_from_total,
)


@pytest.mark.parametrize("value, expected", [("1234.99", "1234"), ("0.5", "0"), ("1000", "1000")])
def test_floor_won(value, expected):
    assert floor_won(Decimal(value)) == Decimal(expected)


@pytest.mark.parametrize("value, expected", [("99999.99", "99990"), ("1009", "1000"), ("10", "10"), ("9.9", "0")])
def test_floor_unit_10(value, expected):
    assert floor_unit(Decimal(value), 10) == Decimal(expected)


def test_floor_cents():
    assert floor_cents(Decimal("721.91799")) == Decimal("721.91")


# ── 부가가치세 ──────────────────────────────────────────────

@pytest.mark.parametrize("supply, vat", [(1_000_000, 100_000), (12_345, 1_234), (9, 0), (10, 1)])
def test_vat_from_supply(supply, vat):
    r = vat_from_supply(supply)
    assert (r.vat, r.total) == (vat, supply + vat)


@pytest.mark.parametrize("total, supply, vat", [(11_000, 10_000, 1_000), (10_000, 9_091, 909), (1_100_000, 1_000_000, 100_000)])
def test_vat_from_total(total, supply, vat):
    r = vat_from_total(total)
    assert (r.supply_amount, r.vat, r.total) == (supply, vat, total)


@pytest.mark.parametrize("total", [1, 99, 10_001, 3_333_333])
def test_vat_from_total_parts_add_up(total):
    r = vat_from_total(total)
    assert r.supply_amount + r.vat == total


# ── 사업소득 원천징수 ────────────────────────────────────────

def test_withholding_basic():
    r = business_income_withholding(1_000_000)
    assert (r.income_tax, r.local_income_tax, r.total_withheld, r.net_payment) == (30_000, 3_000, 33_000, 967_000)


def test_withholding_truncates_below_10_won():
    r = business_income_withholding(3_333_333)  # 3% = 99,999.99
    assert (r.income_tax, r.local_income_tax) == (99_990, 9_990)
    assert r.net_payment == 3_333_333 - 109_980


def test_withholding_small_amount_exemption():
    # 인적 용역이 아닌 사업소득: 3% = 999.9 → 990원 → 1,000원 미만 소액부징수 (소득세법 제86조 제1호)
    r = business_income_withholding(33_330, personal_service=False)
    assert (r.income_tax, r.local_income_tax, r.net_payment) == (0, 0, 33_330)


def test_withholding_exemption_boundary():
    r = business_income_withholding(33_334, personal_service=False)  # 3% = 1,000.02 → 1,000원 → 징수
    assert (r.income_tax, r.local_income_tax) == (1_000, 100)


def test_withholding_personal_service_has_no_small_amount_exemption():
    # 인적 용역 계속·반복 공급 소득은 소액부징수 예외 (소득세법 시행령 제149조의3, 2024.2.29 신설)
    r = business_income_withholding(33_330, personal_service=True)
    assert (r.income_tax, r.local_income_tax, r.net_payment) == (990, 90, 33_330 - 1_080)


def test_withholding_defaults_to_personal_service():
    # 3.3% 프리랜서 소득이 가장 흔한 경우이므로 기본값은 인적 용역
    assert business_income_withholding(33_330).income_tax == 990


# ── 법인세 신고기한 ──────────────────────────────────────────

@pytest.mark.parametrize("fy_end, deadline", [
    (date(2025, 12, 31), date(2026, 3, 31)),
    (date(2026, 6, 30), date(2026, 9, 30)),
    (date(2026, 3, 31), date(2026, 6, 30)),
    (date(2025, 10, 31), date(2026, 1, 31)),
    (date(2025, 11, 30), date(2026, 2, 28)),   # 평년 2월 말일
    (date(2027, 11, 30), date(2028, 2, 29)),   # 윤년 2월 말일
    (date(2025, 12, 15), date(2026, 3, 31)),   # 종료일이 월중이어도 그 달 말일 기준
])
def test_corporate_filing_deadline(fy_end, deadline):
    assert corporate_tax_filing_deadline(fy_end) == deadline

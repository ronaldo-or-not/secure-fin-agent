"""세금 계산.

근거 조항은 국가법령정보센터 Open API로 받은 현행 법령 원문과 대조했다 (2026-11-25 확인).
  부가가치세법 제30조 (시행 2026.1.2) · 법인세법 제60조 제1항 (시행 2026.7.1)
  소득세법 제86조, 제129조 제1항 제3호 (시행 2026.7.1) · 소득세법 시행령 제149조의3 (시행 2026.10.1)
  지방세법 제103조의13 제1항 (시행 2026.7.1) · 국고금 관리법 제47조 제1항 (시행 2026.1.2)
미반영: 성실신고확인서 제출 법인의 신고기한 4개월, 외국인 직업운동가 20%, 공휴일 기한 연장.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from fin_service.money import floor_unit, floor_won

VAT_RATE = Decimal("0.10")                   # 부가가치세법 제30조: 10퍼센트
BUSINESS_INCOME_TAX_RATE = Decimal("0.03")   # 소득세법 제129조 제1항 제3호: 원천징수대상 사업소득 100분의 3
LOCAL_INCOME_TAX_RATIO = Decimal("0.10")     # 지방세법 제103조의13 제1항: 소득세의 100분의 10
SMALL_AMOUNT_EXEMPTION = Decimal(1000)       # 소득세법 제86조 제1호: 원천징수세액 1천원 미만이면 징수하지 않음
                                             # 단, 시행령 제149조의3: 인적 용역을 계속·반복 공급한 소득은 예외(징수함)
# 국고금 관리법 제47조 제1항: 국고금 수입·지출의 10원 미만 끝수는 계산하지 않음 (소득세).
# 지방소득세는 같은 조 제3항이 지방자치단체에 "준용할 수 있다"고만 정한다. 지방세 쪽 직접 근거 조문은
# 확인하지 못했고, 이 서비스는 지방소득세에도 10원 미만 절사를 적용하는 것을 정책으로 정했다.
TAX_TRUNCATION_UNIT = 10
FILING_MONTHS_AFTER_FY_END = 3               # 법인세법 제60조 제1항: 종료일이 속하는 달의 말일부터 3개월 이내


@dataclass(frozen=True)
class VatResult:
    supply_amount: int
    vat: int
    total: int


@dataclass(frozen=True)
class WithholdingResult:
    payment_amount: int
    income_tax: int
    local_income_tax: int
    total_withheld: int
    net_payment: int


def vat_from_supply(supply_amount: int) -> VatResult:
    """공급가액 → 부가세. 세액은 원 미만 절사."""
    supply = Decimal(supply_amount)
    vat = floor_won(supply * VAT_RATE)
    return VatResult(int(supply), int(vat), int(supply + vat))


def vat_from_total(total_amount: int) -> VatResult:
    """공급대가(부가세 포함 합계) → 공급가액·부가세 역산. 세액은 원 미만 절사, 나머지는 공급가액."""
    total = Decimal(total_amount)
    vat = floor_won(total * VAT_RATE / (1 + VAT_RATE))
    return VatResult(int(total - vat), int(vat), int(total))


def business_income_withholding(payment_amount: int, personal_service: bool = True) -> WithholdingResult:
    """사업소득 지급액 → 원천징수 소득세(3%) + 지방소득세(소득세의 10%).

    personal_service: 인적 용역을 계속·반복적으로 공급하고 받은 소득인지 (흔히 말하는 3.3% 프리랜서 소득).
    True면 소액부징수를 적용하지 않는다 (소득세법 시행령 제149조의3, 2024.2.29 신설).
    """
    pay = Decimal(payment_amount)
    income_tax = floor_unit(pay * BUSINESS_INCOME_TAX_RATE, TAX_TRUNCATION_UNIT)
    if not personal_service and income_tax < SMALL_AMOUNT_EXEMPTION:
        income_tax = Decimal(0)
    local_tax = floor_unit(income_tax * LOCAL_INCOME_TAX_RATIO, TAX_TRUNCATION_UNIT)
    withheld = income_tax + local_tax
    return WithholdingResult(
        payment_amount=int(pay),
        income_tax=int(income_tax),
        local_income_tax=int(local_tax),
        total_withheld=int(withheld),
        net_payment=int(pay - withheld),
    )


def corporate_tax_filing_deadline(fiscal_year_end: date) -> date:
    """법인세 과세표준 신고기한: 사업연도 종료일이 속하는 달의 말일부터 3개월이 되는 달의 말일.

    공휴일·토요일 기한 연장은 반영하지 않는다 (법정 기한 그대로).
    """
    month_index = fiscal_year_end.month - 1 + FILING_MONTHS_AFTER_FY_END
    year = fiscal_year_end.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, calendar.monthrange(year, month)[1])

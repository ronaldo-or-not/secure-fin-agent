"""금액 계산 규칙. 금액은 항상 Decimal로 다루고 float를 쓰지 않는다."""
from __future__ import annotations

from decimal import ROUND_DOWN, Decimal


def floor_won(amount: Decimal) -> Decimal:
    """원 미만 절사."""
    return amount.quantize(Decimal(1), rounding=ROUND_DOWN)


def floor_unit(amount: Decimal, unit: int) -> Decimal:
    """unit원 미만 절사. 예: unit=10 이면 10원 미만 절사 (국세 끝수 처리)."""
    u = Decimal(unit)
    return (amount / u).to_integral_value(rounding=ROUND_DOWN) * u


def floor_cents(amount: Decimal) -> Decimal:
    """외화 센트(0.01) 미만 절사."""
    return amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def floor_minor(amount: Decimal, decimals: int) -> Decimal:
    """외화의 최소 단위 미만 절사. decimals=2 → 0.01 (센트), decimals=0 → 1 (엔)."""
    return amount.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN)

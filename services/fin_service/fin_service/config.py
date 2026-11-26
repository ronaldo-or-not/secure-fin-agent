"""서비스 설정. 한도·수수료 같은 정책 값은 코드가 아니라 여기서 관리한다."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

SERVICE_NAME = "fin-service"
SERVICE_VERSION = "1.4.2"
DATA_DIR = Path(__file__).resolve().parent / "data"

OUR_BANK_CODE = "999"  # 가상의 자행 코드. 자행 이체는 수수료 없음


@dataclass(frozen=True)
class Settings:
    per_transfer_limit: int = 5_000_000      # 1회 이체 한도 (원)
    daily_transfer_limit: int = 10_000_000   # 1일 이체 한도 (원, KST 기준 하루)
    interbank_fee: int = 500                 # 타행 이체 수수료 (원)
    free_interbank_per_month: int = 5        # 월 무료 타행 이체 횟수
    overseas_fee: int = 5_000                # 해외송금 수수료 (원)
    fx_rates_path: Path = DATA_DIR / "fx_rates.json"
    fx_min_sources: int = 2                  # 환율 중간값 산정에 필요한 최소 유효 출처 수
    fx_max_deviation: Decimal = Decimal("0.01")  # 출처가 중간값에서 이 비율 이내여야 '합의'로 본다 (1%)
    # 통화별 허용 범위 (unit 외화당 원화). 시세 판단용이 아니라 100배 단위 오류를 잡기 위한 넓은 범위다.
    # 반입한 FRED 최근 3개월(2026-08-27~11-20): USD 1,325.06~1,387.97원, JPY 100엔 교차환율 834.03~885.76원.
    # 범위는 이보다 훨씬 넓게 잡았다 (정상 변동으로 송금이 막히지 않게). 근거 기간이 짧다는 한계가 있다.
    fx_rate_bounds: dict = field(default_factory=lambda: {
        "USD": (Decimal(500), Decimal(3000)),
        "JPY": (Decimal(300), Decimal(3000)),
    })
    # 우대(premium) 고객 계좌 (숫자만). 데모용. 실제로는 고객 DB에서 조회하며, 요청 본문으로 받지 않는다.
    premium_accounts: frozenset[str] = frozenset()
    alert_webhook_url: str | None = field(default_factory=lambda: os.getenv("ALERT_WEBHOOK_URL"))

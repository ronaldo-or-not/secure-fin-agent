"""서비스 설정. 한도·수수료 같은 정책 값은 코드가 아니라 여기서 관리한다."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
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
    alert_webhook_url: str | None = field(default_factory=lambda: os.getenv("ALERT_WEBHOOK_URL"))

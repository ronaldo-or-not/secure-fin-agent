import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from fin_service.config import Settings
from fin_service.fx import FxRates
from fin_service.logging_utils import RECENT_LOGS
from fin_service.main import create_app
from fin_service.transfer import TransferService


class FakeClock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture(autouse=True)
def clear_recent_logs():
    RECENT_LOGS.clear()


def usd(*rates, decimals=2):
    """USD 환율 데이터. 값을 하나만 주면 세 기관이 같은 값을 고시한 것으로 만든다."""
    rates = rates * 3 if len(rates) == 1 else rates
    return {"USD": {"unit": 1, "decimals": decimals,
                    "sources": {f"provider_{i}": r for i, r in enumerate(rates)}}}


def jpy(*rates):
    return {"JPY": {"unit": 100, "decimals": 0, "sources": {f"provider_{i}": r for i, r in enumerate(rates)}}}


@pytest.fixture
def fx_file(tmp_path):
    def make(data: dict):
        path = tmp_path / "fx.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return FxRates(path)
    return make


@pytest.fixture
def clock():
    # 2026-11-25 10:00 KST
    return FakeClock(datetime(2026, 11, 25, 1, 0, tzinfo=UTC))


@pytest.fixture
def service(fx_file, clock):
    return TransferService(Settings(), fx_file(usd("1385.20")), clock)


@pytest.fixture
def alerts():
    return []


@pytest.fixture
def client(fx_file, clock, alerts):
    app = create_app(Settings(alert_webhook_url=None), fx_file(usd("1385.20")), clock, alerts.append)
    return TestClient(app)

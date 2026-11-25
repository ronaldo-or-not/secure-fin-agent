import json

from conftest import jpy, usd
from fastapi.testclient import TestClient

from fin_service.config import Settings
from fin_service.main import create_app

A = "110-123-456789"
B = "220-456-789012"


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert "X-Trace-Id" in r.headers


def test_vat_endpoint(client):
    assert client.post("/tax/vat", json={"supply_amount": 12_345}).json() == {
        "supply_amount": 12_345, "vat": 1_234, "total": 13_579}


def test_vat_from_total_endpoint(client):
    assert client.post("/tax/vat/from-total", json={"total_amount": 11_000}).json()["vat"] == 1_000


def test_withholding_endpoint(client):
    assert client.post("/tax/withholding/business", json={"payment_amount": 1_000_000}).json()["total_withheld"] == 33_000


def test_withholding_endpoint_small_amount(client):
    small = {"payment_amount": 33_330}
    assert client.post("/tax/withholding/business", json=small).json()["income_tax"] == 990
    assert client.post("/tax/withholding/business", json={**small, "personal_service": False}).json()["income_tax"] == 0


def test_filing_deadline_endpoint(client):
    r = client.get("/tax/corporate/filing-deadline", params={"fiscal_year_end": "2025-11-30"})
    assert r.json()["deadline"] == "2026-02-28"


def test_transfer_endpoint(client):
    r = client.post("/transfers", json={"from_account": A, "to_account": B, "to_bank": "004", "amount": 50_000})
    assert r.status_code == 200 and r.json()["fee"] == 0


def test_limit_exceeded_is_422_without_alert(client, alerts):
    r = client.post("/transfers", json={"from_account": A, "to_account": B, "to_bank": "004", "amount": 5_000_001})
    assert r.status_code == 422 and r.json()["error"] == "limit_exceeded"
    assert alerts == []


def test_rejects_non_positive_amount(client, alerts):
    for amount in (0, -1000):
        r = client.post("/tax/vat", json={"supply_amount": amount})
        assert r.status_code == 422
    assert alerts == []


def test_rejects_bad_account_format(client):
    for bad in ("1101234", "11-22-33", "2026-11-25"):  # 형식 오류, 너무 짧음, 날짜
        r = client.post("/transfers", json={"from_account": bad, "to_account": B, "to_bank": "004", "amount": 1_000})
        assert r.status_code == 422, bad


def test_overseas_endpoint(client):
    r = client.post("/transfers/overseas", json={"from_account": A, "amount_krw": 1_385_200})
    assert r.status_code == 200 and r.json()["foreign_amount"] == "1000.00"


def test_fx_unavailable_is_503_with_warning_alert(fx_file, clock, alerts):
    app = create_app(Settings(alert_webhook_url=None), fx_file(usd(".", ".", "1385.20")), clock, alerts.append)
    r = TestClient(app).post("/transfers/overseas", json={"from_account": A, "amount_krw": 10_000})
    assert r.status_code == 503
    assert len(alerts) == 1 and alerts[0]["severity"] == "warning"


def test_overseas_jpy_endpoint(fx_file, clock, alerts):
    app = create_app(Settings(alert_webhook_url=None), fx_file({**usd("1385.20"), **jpy("934.10", "933.80")}),
                     clock, alerts.append)
    r = TestClient(app).post("/transfers/overseas", json={"from_account": A, "amount_krw": 100_000, "currency": "JPY"})
    assert r.status_code == 200
    assert (r.json()["rate"], r.json()["unit"], r.json()["foreign_amount"]) == ("933.95", 100, "10707")


class ExplodingFx:
    def quote(self, currency):
        raise RuntimeError(f"환율 DB 타임아웃 (요청 계좌 {A})")


def test_unhandled_error_is_500_with_critical_alert(clock, alerts):
    app = create_app(Settings(alert_webhook_url=None), ExplodingFx(), clock, alerts.append)
    client = TestClient(app)
    client.post("/tax/vat", json={"supply_amount": 1_000})  # 직전 로그 남기기
    r = client.post("/transfers/overseas", json={"from_account": A, "amount_krw": 10_000})

    assert r.status_code == 500
    assert r.json()["trace_id"] == r.headers["X-Trace-Id"]
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert["severity"] == "critical"
    assert alert["endpoint"] == "POST /transfers/overseas"
    assert alert["error_type"] == "RuntimeError"
    assert alert["trace_id"] == r.json()["trace_id"]
    assert "transfer.py" in alert["traceback"]           # Agent가 원인 위치를 찾을 수 있어야 함
    assert any(log["event"] == "request" for log in alert["recent_logs"])
    assert A not in json.dumps(alert, ensure_ascii=False)  # 알림에 계좌번호 원문 금지

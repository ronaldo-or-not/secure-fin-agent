"""뮤테이션 테스트(mutmut)에서 살아남은 변형으로 찾은 테스트 공백을 메우는 테스트.

각 테스트 위 주석에 어떤 변형이 살아남았었는지 적었다.
가장 큰 교훈: 테스트가 끼워 넣은 가짜 부품(알림 수신기·시계·환율)만 검증하고, 실제 운영 배선은 검증하지 않았다.
"""
import json
import logging
import time
from datetime import UTC, datetime

import httpx
import pytest
from conftest import jpy, usd
from fastapi.testclient import TestClient

from fin_service import alerts, logging_utils
from fin_service.config import OUR_BANK_CODE, Settings
from fin_service.fx import FxRateUnavailable
from fin_service.main import create_app
from fin_service.tax import business_income_withholding
from fin_service.transfer import LimitExceeded, TransferService

A = "110-123-456789"
B = "220-456-789012"
OTHER_BANK = "004"
ALERT_KEYS = {"service", "version", "severity", "trace_id", "endpoint", "error_type", "message",
              "traceback", "recent_logs", "occurred_at"}


# ── 실제 운영 배선 ───────────────────────────────────────────

class PostSpy:
    def __init__(self, fail: bool = False):
        self.calls: list[tuple[str, dict]] = []
        self.fail = fail

    def __call__(self, url, json=None, timeout=None):
        self.calls.append((url, json))
        self.timeouts = [*getattr(self, "timeouts", []), timeout]
        if self.fail:
            raise httpx.ConnectError("연결 실패")
        return httpx.Response(200, request=httpx.Request("POST", url))


# 변형 생존: 기본 알림 전송을 `lambda payload: None` 으로 바꿔도 통과 (테스트가 항상 가짜 수신기를 주입했음)
def test_default_wiring_sends_alert_to_webhook(monkeypatch):
    spy = PostSpy()
    monkeypatch.setattr(alerts.httpx, "post", spy)

    def explode(self, *args, **kwargs):
        raise RuntimeError("환율 DB 타임아웃")

    monkeypatch.setattr(TransferService, "overseas", explode)
    client = TestClient(create_app(Settings(alert_webhook_url="http://alert.test/hook")))
    r = client.post("/transfers/overseas", json={"from_account": A, "amount_krw": 10_000})
    alerts.flush()

    assert r.status_code == 500
    assert len(spy.calls) == 1
    url, payload = spy.calls[0]
    assert url == "http://alert.test/hook"
    assert payload["severity"] == "critical" and payload["trace_id"] == r.json()["trace_id"]


# 변형 생존: 시계·환율을 주입하지 않는 기본 경로(TransferService(None, fx), FxRates(None) 등)
def test_default_wiring_uses_real_clock_and_rate_file():
    client = TestClient(create_app(Settings(alert_webhook_url=None)))
    usd_r = client.post("/transfers/overseas", json={"from_account": A, "amount_krw": 1_385_200})
    jpy_r = client.post("/transfers/overseas", json={"from_account": A, "amount_krw": 100_000, "currency": "JPY"})
    assert (usd_r.status_code, usd_r.json()["rate"]) == (200, "1385.20")
    assert (jpy_r.status_code, jpy_r.json()["rate"], jpy_r.json()["unit"]) == (200, "933.95", 100)


# ── 알림 계약 (2주차 n8n이 이 필드를 읽는다) ─────────────────────

# 변형 생존: 페이로드 키 이름 변경("SERVICE", "XXversionXX"…), occurred_at 시간대 제거
def test_alert_payload_contract(fx_file, clock, alerts):
    class Boom:
        def quote(self, currency):
            raise RuntimeError("boom")

    app = create_app(Settings(alert_webhook_url=None), Boom(), clock, alerts.append)
    TestClient(app).post("/transfers/overseas", json={"from_account": A, "amount_krw": 10_000})
    payload = alerts[0]
    assert set(payload) == ALERT_KEYS
    assert (payload["service"], payload["message"]) == ("fin-service", "boom")
    assert datetime.fromisoformat(payload["occurred_at"]).utcoffset().total_seconds() == 0


def test_send_alert_posts_when_url_set(monkeypatch):
    spy = PostSpy()
    monkeypatch.setattr(alerts.httpx, "post", spy)
    alerts.send_alert({"severity": "critical", "trace_id": "t1", "error_type": "RuntimeError"}, "http://alert.test/hook")
    alerts.flush()
    assert spy.calls == [("http://alert.test/hook",
                          {"severity": "critical", "trace_id": "t1", "error_type": "RuntimeError"})]
    # 변형 생존: timeout 인자 삭제. 알림 서버가 응답하지 않으면 요청 처리가 무한정 막힌다
    assert spy.timeouts[0] is not None and spy.timeouts[0] <= 5


# 변형 생존: alert_raised 운영 로그의 필드·레벨을 바꿔도 통과
def test_alert_raised_log_fields(caplog):
    with caplog.at_level(logging.ERROR, logger="fin_service"):
        alerts.send_alert({"severity": "critical", "trace_id": "t1", "error_type": "RuntimeError"}, None)
    log = logging_utils.RECENT_LOGS[-1]
    assert log == {**log, "event": "alert_raised", "severity": "critical", "trace_id": "t1",
                   "error_type": "RuntimeError"}
    assert caplog.records[-1].levelno == logging.ERROR


def test_send_alert_skips_without_url(monkeypatch):
    spy = PostSpy()
    monkeypatch.setattr(alerts.httpx, "post", spy)
    alerts.send_alert({"severity": "critical"}, None)
    assert spy.calls == []
    assert logging_utils.RECENT_LOGS[-1]["event"] == "alert_raised"


def test_send_alert_failure_is_logged_not_raised(monkeypatch, caplog):
    monkeypatch.setattr(alerts.httpx, "post", PostSpy(fail=True))
    with caplog.at_level(logging.ERROR, logger="fin_service"):
        alerts.send_alert({"severity": "critical", "trace_id": "t9"}, "http://alert.test/hook")
        alerts.flush()
    log = logging_utils.RECENT_LOGS[-1]
    assert (log["event"], log["error"], log["trace_id"]) == ("alert_delivery_failed", "ConnectError", "t9")
    failure = [r for r in caplog.records if "alert_delivery_failed" in r.getMessage()]
    assert [r.levelno for r in failure] == [logging.ERROR]
    assert not alerts._pending  # 끝난 전송은 대기 목록에서 빠져야 한다 (누수 방지)


def test_slow_webhook_does_not_block_caller(monkeypatch):
    # 수정 전 재현: 동기 전송이라 웹훅이 느리면 요청 처리(이벤트 루프)가 그만큼 멈췄다
    import threading
    import time

    release = threading.Event()

    def slow_post(url, json=None, timeout=None):
        release.wait(5)
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(alerts.httpx, "post", slow_post)
    start = time.perf_counter()
    alerts.send_alert({"severity": "critical"}, "http://alert.test/hook")
    elapsed = time.perf_counter() - start
    release.set()
    alerts.flush()
    assert elapsed < 0.5


def test_webhook_http_error_status_is_logged(monkeypatch):
    # 수정 전에는 4xx·5xx 응답을 성공으로 간주했다
    monkeypatch.setattr(alerts.httpx, "post",
                        lambda url, json=None, timeout=None: httpx.Response(500, request=httpx.Request("POST", url)))
    alerts.send_alert({"severity": "critical"}, "http://alert.test/hook")
    alerts.flush()
    assert logging_utils.RECENT_LOGS[-1]["error"] == "HTTPStatusError"


# ── 로그 ──────────────────────────────────────────────────

# 변형 생존: 타임스탬프를 시간대 없는 로컬 시각(datetime.now(None))으로 바꿔도 통과
def test_log_timestamp_is_utc_aware():
    record = logging_utils.log_event("probe")
    assert datetime.fromisoformat(record["ts"]).utcoffset().total_seconds() == 0


# 변형 생존: 로그 핸들러·포맷 설정을 망가뜨려도 통과 (stdout 출력 형식을 검사하지 않았음)
def test_log_line_on_stdout_is_json(monkeypatch, capsys):
    monkeypatch.setattr(logging_utils, "LOGGER_NAME", f"fin_service_test_{time.time_ns()}")
    logging_utils.log_event("probe", amount=1_000, memo="한글")
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(line)["memo"] == "한글"
    assert "\\u" not in line  # 한글이 이스케이프되지 않아야 로그 검색이 됨


# 변형 생존: 감사 로그의 거래 ID·금액·수수료·은행 필드를 지워도 통과
def test_transfer_audit_log_fields(service):
    r = service.transfer(A, B, OTHER_BANK, 12_345)
    log = logging_utils.RECENT_LOGS[-1]
    assert log == {**log, "event": "transfer_completed", "transfer_id": r.transfer_id, "to_bank": OTHER_BANK,
                   "from_account": "***-***-**6789",
                   "amount": 12_345, "fee": 0, "to_account": "***-***-**9012"}


def test_overseas_audit_log_fields(service):
    r = service.overseas(A, 1_385_200)
    log = logging_utils.RECENT_LOGS[-1]
    assert log == {**log, "event": "overseas_completed", "transfer_id": r.transfer_id, "amount_krw": 1_385_200,
                   "from_account": "***-***-**6789",
                   "currency": "USD", "rate": "1385.20", "unit": 1, "sources_used": 3, "foreign_amount": "1000.00"}


# ── 이체 ──────────────────────────────────────────────────

# 변형 생존: 해외송금이 1일 누적액을 `+=` 대신 `=` 로 덮어써도 통과 → 국내 이체 후 해외송금으로 한도 우회 가능
def test_overseas_after_domestic_accumulates_daily_total(service):
    service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
    service.overseas(A, 5_000_000)
    with pytest.raises(LimitExceeded, match="1일"):
        service.transfer(A, B, OUR_BANK_CODE, 1)


# 변형 생존: 수수료 판정에서 은행 코드를 무시해도 통과 (무료 횟수가 남아 있으면 결과가 같았음)
def test_same_bank_free_even_after_quota_exhausted(service):
    for _ in range(5):
        service.transfer(A, B, OTHER_BANK, 1_000)
    assert service.transfer(A, B, OTHER_BANK, 1_000).fee == 500
    assert service.transfer(A, B, OUR_BANK_CODE, 1_000).fee == 0


def test_transfer_result_fields(service):
    r = service.transfer(A, B, OUR_BANK_CODE, 1_000)
    assert len(r.transfer_id) == 12 and int(r.transfer_id, 16) >= 0
    o = service.overseas(A, 1_385_200)
    assert (o.amount_krw, o.currency, len(o.transfer_id)) == (1_385_200, "USD", 12)


# ── 시간대 ─────────────────────────────────────────────────

# 변형 생존: astimezone(KST) → astimezone(None)(컴퓨터 시간대). 개발 PC가 KST라 결과가 같았음.
# 서버·Docker(UTC)에서는 날짜가 틀어진다 → 프로세스 시간대를 바꿔 가며 검사
@pytest.mark.parametrize("tz", ["UTC", "America/New_York"])
def test_kst_day_boundary_independent_of_machine_timezone(service, clock, monkeypatch, tz):
    monkeypatch.setenv("TZ", tz)
    time.tzset()
    try:
        clock.now = datetime(2026, 11, 25, 14, 59, tzinfo=UTC)  # 11/25 23:59 KST
        service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
        service.transfer(A, B, OUR_BANK_CODE, 5_000_000)
        clock.now = datetime(2026, 11, 25, 15, 0, tzinfo=UTC)   # 11/26 00:00 KST
        assert service.transfer(A, B, OUR_BANK_CODE, 5_000_000).daily_total == 5_000_000
    finally:
        monkeypatch.undo()
        time.tzset()


# 변형 생존: 기본 시계가 시간대 없는 로컬 시각(datetime.now(None))을 반환해도 통과.
# 시간대 없는 시각은 astimezone 시 "컴퓨터 시간대"로 해석되어 서버(UTC)에서 날짜가 틀어진다
def test_default_clock_is_utc_aware():
    from fin_service.transfer import _utc_now
    assert _utc_now().utcoffset().total_seconds() == 0


# 변형 생존: create_app에 주입한 시계를 무시하고 기본 시계를 써도 통과
def test_app_uses_injected_clock(fx_file, clock, alerts):
    client = TestClient(create_app(Settings(alert_webhook_url=None), fx_file(usd("1385.20")), clock, alerts.append))
    body = {"from_account": A, "to_account": B, "to_bank": OUR_BANK_CODE, "amount": 5_000_000}
    clock.now = datetime(2026, 11, 25, 14, 59, tzinfo=UTC)  # 11/25 23:59 KST
    assert client.post("/transfers", json=body).status_code == 200
    assert client.post("/transfers", json=body).status_code == 200
    assert client.post("/transfers", json=body).status_code == 422   # 1일 한도
    clock.now = datetime(2026, 11, 25, 15, 0, tzinfo=UTC)   # 11/26 00:00 KST
    assert client.post("/transfers", json=body).status_code == 200


# ── 환율 데이터 검증 ─────────────────────────────────────────

# 변형 생존: 고시 단위 기본값 1 → 2 등. 기본값이 있으면 JPY의 unit 누락 시 100배 오류가 조용히 발생
@pytest.mark.parametrize("entry", [
    {"decimals": 0, "sources": {"a": "934.10", "b": "933.80"}},            # unit 없음
    {"unit": 100, "sources": {"a": "934.10", "b": "933.80"}},              # decimals 없음
    {"unit": 0, "decimals": 0, "sources": {"a": "934.10", "b": "933.80"}},
    {"unit": "백", "decimals": 0, "sources": {"a": "934.10", "b": "933.80"}},
])
def test_quote_requires_unit_and_decimals(fx_file, entry):
    with pytest.raises(FxRateUnavailable, match="단위"):
        fx_file({"JPY": entry}).quote("JPY")


# 변형 생존: 출처 목록 키가 아예 없을 때의 기본값({} → None)
def test_quote_without_sources_key(fx_file):
    with pytest.raises(FxRateUnavailable, match="유효한 환율 출처 0곳"):
        fx_file({"USD": {"unit": 1, "decimals": 2}}).quote("USD")


# 변형 생존: `value > 0` → `value > 1`. 1원 미만으로 고시되는 통화(예: 1단위 기준 인도네시아 루피아)도 유효해야 함
def test_quote_accepts_rates_below_one(fx_file):
    q = fx_file({"IDR": {"unit": 1, "decimals": 0, "sources": {"a": "0.0850", "b": "0.0852"}}}).quote("IDR")
    assert (q.currency, str(q.rate)) == ("IDR", "0.0851")


def test_quote_reports_currency(fx_file):
    assert fx_file({**usd("1385.20"), **jpy("934.10", "933.80")}).quote("JPY").currency == "JPY"


def test_rate_shortcut(fx_file):
    assert str(fx_file(usd("1385.20")).rate("USD")) == "1385.20"


# ── 세금 ──────────────────────────────────────────────────

def test_withholding_reports_payment_amount():
    assert business_income_withholding(1_000_000).payment_amount == 1_000_000



def test_log_event_serializes_non_json_values():
    # default=str 이 없으면 Decimal 같은 값을 로그에 넣는 순간 예외가 난다
    from decimal import Decimal
    record = logging_utils.log_event("x", amount=Decimal("1.50"))
    assert record["amount"] == Decimal("1.50")


def test_alert_delivery_works_in_forked_child(monkeypatch):
    # 스레드 풀을 만든 뒤 fork한 자식 프로세스에서도 알림이 전송돼야 한다.
    # 수정 전: 자식에서 전송 0건, 제한 시간까지 대기 (뮤테이션 도구가 fork로 돌면서 결과가 들쭉날쭉해서 발견)
    import os
    import warnings

    spy = PostSpy()
    monkeypatch.setattr(alerts.httpx, "post", spy)
    alerts.send_alert({"severity": "critical"}, "http://alert.test/hook")
    alerts.flush()
    read_fd, write_fd = os.pipe()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # 멀티스레드 상태의 fork 경고
        pid = os.fork()
    if pid == 0:
        spy.calls.clear()
        alerts.send_alert({"severity": "critical"}, "http://alert.test/hook")
        alerts.flush(timeout=3)
        os.write(write_fd, str(len(spy.calls)).encode())
        os._exit(0)
    os.close(write_fd)
    os.waitpid(pid, 0)
    assert os.read(read_fd, 10) == b"1"

"""보안·금전 회귀 테스트. '수정 전' 설명은 실제로 재현했던 동작이다 (경위: docs/challenges.md)."""
import re
import threading
import time

import pytest
from conftest import usd
from fastapi.testclient import TestClient

from fin_service import tax
from fin_service.config import Settings
from fin_service.fx import FxRateUnavailable
from fin_service.logging_utils import mask_text
from fin_service.main import MAX_WON, create_app
from fin_service.transfer import LimitExceeded, TransferService, account_key

A = "110-123-456789"
B = "220-456-789012"


# ── 1일 한도 우회 ────────────────────────────────────────────

def test_same_digits_with_different_hyphens_share_daily_limit(service):
    # 수정 전: 하이픈 위치만 바꾸면 한도가 새로 시작돼 1,000만 원 한도에서 3,000만 원이 승인됐다
    service.transfer("110-123-456789", B, "999", 5_000_000)
    service.transfer("1101-23-456789", B, "999", 5_000_000)
    with pytest.raises(LimitExceeded, match="1일"):
        service.transfer("11-0123-456789", B, "999", 1)


def test_fullwidth_digits_normalize_to_same_account():
    assert account_key("１１０-１２３-４５６７８９") == account_key(A) == "110123456789"


def test_api_rejects_fullwidth_digits(client):
    # 수정 전: 정규식 \d 가 전각 숫자를 받아들였다
    r = client.post("/transfers", json={"from_account": "１１０-１２３-４５６７８９", "to_account": B,
                                        "to_bank": "999", "amount": 1_000})
    assert r.status_code == 422


def test_api_daily_limit_across_formats(client):
    codes = [client.post("/transfers", json={"from_account": acc, "to_account": B, "to_bank": "999",
                                             "amount": 5_000_000}).status_code
             for acc in ("110-123-456789", "1101-23-456789", "11-0123-456789")]
    assert codes == [200, 200, 422]


# ── 경쟁 조건 ───────────────────────────────────────────────

class SlowFeeService(TransferService):
    """한도 확인과 누적 사이에 시간이 걸리게 만들어 경쟁 조건 창을 넓힌다."""

    def interbank_fee(self, *args):
        time.sleep(0.01)
        return super().interbank_fee(*args)


def test_concurrent_transfers_cannot_exceed_daily_limit(fx_file, clock):
    svc = SlowFeeService(Settings(), fx_file(usd("1385.20")), clock)
    approved, barrier = [], threading.Barrier(10)

    def worker():
        barrier.wait()
        try:
            svc.transfer(A, B, "004", 5_000_000)
            approved.append(1)
        except LimitExceeded:
            pass

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(approved) == 2  # 1일 한도 1,000만 원 = 500만 원 × 2


# ── 고객 등급 위조 ──────────────────────────────────────────

def test_client_cannot_choose_customer_tier(client):
    # 수정 전: 요청에 customer_tier="premium"을 넣으면 누구나 수수료가 면제됐다
    r = client.post("/transfers", json={"from_account": A, "to_account": B, "to_bank": "004", "amount": 1_000,
                                        "customer_tier": "premium"})
    assert r.status_code == 422


def test_unknown_fields_are_rejected_everywhere(client):
    assert client.post("/tax/vat", json={"supply_amount": 1_000, "rate": "0"}).status_code == 422


# ── 알림 마스킹 ─────────────────────────────────────────────

class LeakyFx:
    def __init__(self, message):
        self.message = message

    def quote(self, currency):
        raise RuntimeError(self.message)


@pytest.mark.parametrize("pad", range(480, 500))
def test_account_on_truncation_boundary_is_masked(clock, alerts, pad):
    # 수정 전: 500자로 먼저 자르고 마스킹해서, 경계에 걸린 계좌 조각(pad 489, 490)이 평문으로 나갔다
    app = create_app(Settings(alert_webhook_url=None), LeakyFx("x" * pad + f" {A} 조회 실패"), clock, alerts.append)
    TestClient(app).post("/transfers/overseas", json={"from_account": B, "amount_krw": 10_000})
    msg = alerts[0]["message"]
    assert len(msg) <= 500
    assert not re.search(r"110|123|4567", msg), msg[-30:]


@pytest.mark.parametrize("raw", ["110123456789", "주민번호 900101-1234567 확인", "9001011234567"])
def test_mask_text_other_formats(raw):
    masked = mask_text(raw)
    assert "*" in masked
    assert not re.search(r"\d{5,}", masked.replace("-", "")), masked


@pytest.mark.parametrize("raw,expected", [
    ("카드 1234-5678-9012-3456", "카드 ****-****-****-3456"),   # 수정 전: ****-****-9012-3456 (8자리 노출)
    ("１１０－１２３－４５６７８９", "***-***-**6789"),            # 전각 숫자·하이픈
])
def test_mask_text_card_and_fullwidth(raw, expected):
    assert mask_text(raw) == expected


def test_rrn_fully_masked():
    assert mask_text("900101-1234567") == "******-*******"


# ── 사용자 입력만으로 장애 알림 ─────────────────────────────

@pytest.mark.parametrize("path,body", [("/tax/vat", {"supply_amount": 10**29}),
                                       ("/tax/vat/from-total", {"total_amount": MAX_WON + 1}),
                                       ("/transfers", {"from_account": A, "to_account": B, "to_bank": "004",
                                                       "amount": 10**20})])
def test_huge_amounts_are_422_without_alert(client, alerts, path, body):
    # 수정 전: 10**29원 → Decimal 연산 오류로 500 + critical 알림 (사용자가 장애 대응 Agent를 깨울 수 있었음)
    assert client.post(path, json=body).status_code == 422
    assert alerts == []


@pytest.mark.parametrize("day", ["9999-10-31", "1899-12-31"])
def test_out_of_range_fiscal_year_is_422_without_alert(client, alerts, day):
    r = client.get("/tax/corporate/filing-deadline", params={"fiscal_year_end": day})
    assert r.status_code == 422 and alerts == []


def test_vat_invariant_holds_at_max_amount():
    # 수정 전: 10**28 이상에서 공급가액 + 부가세 ≠ 합계 (Decimal 기본 정밀도 28자리)
    for amount in (MAX_WON, MAX_WON - 1, 999_999_999_999):
        r = tax.vat_from_total(amount)
        assert r.supply_amount + r.vat == r.total == amount
        r = tax.vat_from_supply(amount)
        assert r.supply_amount + r.vat == r.total


def test_over_limit_overseas_is_422_even_when_fx_is_down(fx_file, clock, alerts):
    # 수정 전: 환율을 먼저 조회해서, 한도 초과 요청도 환율 장애 중엔 503 + 운영 알림을 만들었다
    app = create_app(Settings(alert_webhook_url=None), fx_file(usd(".", ".", ".")), clock, alerts.append)
    r = TestClient(app).post("/transfers/overseas", json={"from_account": A, "amount_krw": 6_000_000})
    assert r.status_code == 422 and alerts == []


def test_fx_failure_does_not_consume_limit(fx_file, clock):
    svc = TransferService(Settings(), fx_file(usd(".", ".", ".")), clock)
    with pytest.raises(FxRateUnavailable):
        svc.overseas(A, 5_000_000)
    assert sum(svc._daily_total.values()) == 0


@pytest.mark.parametrize("payload", [{"message": "＂"}, {"recent_logs": [{"path": "/＂"}]}, {"m": "＼"},
                                     {"amount_krw": 1_000_000_000_000}])
def test_scrub_never_breaks_payload(payload):
    from fin_service.alerts import scrub
    out = scrub(payload)
    assert set(out) == set(payload)


def test_user_controlled_path_cannot_suppress_alerts(fx_file, clock, alerts):
    app = create_app(Settings(alert_webhook_url=None), LeakyFx(f"계좌 {A}"), clock, alerts.append)
    c = TestClient(app)
    c.get("/＂")  # 요청 로그(RECENT_LOGS)에 전각 따옴표 경로가 남는다
    r = c.post("/transfers/overseas", json={"from_account": B, "amount_krw": 10_000})
    assert r.status_code == 500 and len(alerts) == 1
    assert A not in str(alerts[0])


def test_trace_ids_are_not_masked():
    # 16진수 trace_id에 숫자가 길게 이어지는 경우 (실제로 테스트가 가끔 실패해서 발견)
    from fin_service.alerts import scrub
    payload = {"trace_id": "f88498728293", "recent_logs": [{"trace_id": "f88498728293", "transfer_id": "1234567890ab"}],
               "message": f"계좌 {A}"}
    out = scrub(payload)
    assert out["trace_id"] == "f88498728293"
    assert out["recent_logs"][0] == {"trace_id": "f88498728293", "transfer_id": "1234567890ab"}
    assert A not in out["message"]


def test_daily_limit_checked_before_fx_lookup(fx_file, clock):
    # 오늘 한도를 다 쓴 계좌가 환율 장애 중에 해외송금을 하면 503(운영 알림)이 아니라 한도 초과(422)여야 한다
    svc = TransferService(Settings(), fx_file(usd(".", ".", ".")), clock)
    svc._daily_total[(account_key(A), svc._today_kst())] = 10_000_000
    with pytest.raises(LimitExceeded, match="1일"):
        svc.overseas(A, 1_000)


class SlowFx:
    """환율 조회가 느린 상황: 사전 한도 확인은 모두 통과한 뒤 잠금 안에서 다시 확인해야 한다."""

    def __init__(self, fx):
        self.fx = fx

    def quote(self, currency):
        time.sleep(0.02)
        return self.fx.quote(currency)


def test_concurrent_overseas_rechecks_limit_inside_lock(fx_file, clock):
    svc = TransferService(Settings(), SlowFx(fx_file(usd("1385.20"))), clock)
    approved, barrier = [], threading.Barrier(6)

    def worker():
        barrier.wait()
        try:
            svc.overseas(A, 5_000_000)
            approved.append(1)
        except LimitExceeded:
            pass

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(approved) == 2


def test_scrub_handles_non_string_values():
    from datetime import date
    from decimal import Decimal

    from fin_service.alerts import scrub
    out = scrub({"none": None, "flag": True, "ratio": 1.5, "count": 3, "day": date(2026, 11, 25),
                 "amount": Decimal(110123456789), "nested": [{"acct": A}], "pair": (A, 1)})
    assert (out["none"], out["flag"], out["ratio"], out["count"]) == (None, True, 1.5, 3)
    assert out["day"] == "2026-11-25"                    # 그 밖의 객체는 문자열로 바꿔서 검사
    assert out["amount"] == "********6789"               # 문자열로 바꾼 값도 마스킹 대상
    assert out["nested"] == [{"acct": "***-***-**6789"}] and out["pair"] == ["***-***-**6789", 1]


def test_long_traceback_keeps_the_end(clock, alerts):
    # 원인은 트레이스백 끝(가장 안쪽 호출)에 있다. 자를 때 앞이 아니라 끝을 남겨야 한다
    class DeepFx:
        def quote(self, currency, depth=0):
            if depth < 200:
                return self.quote(currency, depth + 1)
            raise RuntimeError("가장 안쪽 원인")

    app = create_app(Settings(alert_webhook_url=None), DeepFx(), clock, alerts.append)
    TestClient(app).post("/transfers/overseas", json={"from_account": A, "amount_krw": 10_000})
    tb = alerts[0]["traceback"]
    assert len(tb) == 4000
    assert tb.rstrip().endswith("RuntimeError: 가장 안쪽 원인")
    assert re.search(r'\n  File "', tb)  # 프레임이 원래 형식(줄 단위)으로 이어져 있어야 함

"""환율 방어 규칙 회귀 테스트 (경위: docs/challenges.md)."""
import json
from decimal import Decimal

import pytest
from conftest import jpy, usd
from fastapi.testclient import TestClient

from fin_service.config import Settings
from fin_service.fx import FxRates, FxRateUnavailable
from fin_service.logging_utils import RECENT_LOGS
from fin_service.main import create_app

A = "110-123-456789"


def test_two_sources_disagreeing_are_rejected(fx_file):
    # 수정 전 실제 재현: 한 곳이 단위 오류(9.34)를 내면 중간값 = 평균 = 471.72원이 알림 없이 고시됐다.
    # 토스뱅크 엔화 오고시(2026-03, 100엔당 약 472원 보도)와 같은 크기의 오류다.
    with pytest.raises(FxRateUnavailable):
        fx_file(jpy("934.10", "9.34")).quote("JPY")


def test_api_blocks_disagreeing_rate_with_warning_alert(fx_file, clock, alerts):
    app = create_app(Settings(alert_webhook_url=None), fx_file({**usd("1385.20"), **jpy("934.10", "9.34")}),
                     clock, alerts.append)
    r = TestClient(app).post("/transfers/overseas", json={"from_account": A, "amount_krw": 100_000, "currency": "JPY"})
    assert r.status_code == 503
    assert [a["severity"] for a in alerts] == ["warning"]


def test_one_outlier_among_three_is_outvoted_and_logged(fx_file):
    q = fx_file(usd("1385.20", "1386.00", "13.85")).quote("USD")
    assert (str(q.rate), q.sources_used) == ("1385.20", 3)
    outlier = [r for r in RECENT_LOGS if r["event"] == "fx_source_outlier"]
    assert outlier and outlier[0]["outliers"] == ["13.85"]


def test_even_split_is_rejected(fx_file):
    # 2 대 2로 갈리면 과반이 없으므로 어느 쪽도 믿지 않는다
    with pytest.raises(FxRateUnavailable):
        fx_file(jpy("934.10", "933.80", "9.34", "9.33")).quote("JPY")


def test_small_spread_within_tolerance_is_accepted(fx_file):
    # 기관별 고시 차이(0.1% 내외)는 정상이다
    assert str(fx_file(usd("1385.20", "1386.00", "1384.80")).quote("USD").rate) == "1385.20"


def test_deviation_boundary_is_one_percent_from_median(fx_file):
    # 1000.00·1020.20 → 중간값 1010.10, 각각 10.10 차이 = 0.9999% → 합의
    assert str(fx_file(usd("1000.00", "1020.20")).quote("USD").rate) == "1010.10"
    # 1000.00·1020.40 → 중간값 1010.20, 각각 10.20 차이 = 1.0097% → 이탈
    with pytest.raises(FxRateUnavailable):
        fx_file(usd("1000.00", "1020.40")).quote("USD")


def test_consistent_unit_error_is_caught_by_bounds(tmp_path):
    # 모든 출처가 같은 단위 오류를 내면 합의 검사는 통과한다 → 통화별 허용 범위가 마지막 방어선
    path = tmp_path / "fx.json"
    path.write_text(json.dumps(jpy("9.34", "9.33")))
    fx = FxRates(path, bounds=Settings().fx_rate_bounds)
    with pytest.raises(FxRateUnavailable, match="허용 범위"):
        fx.quote("JPY")


def test_default_app_applies_bounds_to_shipped_data():
    fx = create_app(Settings(alert_webhook_url=None)).state.transfers.fx
    assert fx.bounds == Settings().fx_rate_bounds
    assert fx.max_deviation == Decimal("0.01")
    assert fx.quote("JPY").rate == Decimal("933.95")


@pytest.mark.parametrize("data", [
    {"USD": ["1385.20"]},                                                    # 항목이 사전이 아님
    {"USD": {"unit": 1, "decimals": 2, "sources": ["1385.20", "1386.00"]}},  # sources가 목록
    {"USD": {"unit": 1.5, "decimals": 2, "sources": {"a": "1385.20", "b": "1385.20"}}},  # 1로 조용히 바뀌면 안 됨
    {"USD": {"unit": True, "decimals": 2, "sources": {"a": "1385.20", "b": "1385.20"}}},
    {"USD": {"unit": 1, "decimals": 99, "sources": {"a": "1385.20", "b": "1385.20"}}},
    {"USD": {"unit": 1, "decimals": 2, "sources": {"a": ["1385"], "b": {"v": 1}, "c": "1386"}}},  # 수정 전 500
])
def test_malformed_entries_are_unavailable_not_crash(fx_file, data):
    # 수정 전: 형식이 틀리면 AttributeError 등으로 500(critical)이 났다
    with pytest.raises(FxRateUnavailable):
        fx_file(data).quote("USD")


# ── 뮤테이션 테스트(Day 4 재실행)에서 살아남은 변형을 잡는 테스트 ──────────

def test_two_agreeing_out_of_four_is_not_a_majority(fx_file):
    # 중간값 933.95에서 합의 2곳(최소 조건은 충족)이지만 4곳 중 과반이 아니므로 거부.
    # `or` → `and`, `* 2` → `* 3`, `<=` → `<` 변형이 살아남았던 경우
    with pytest.raises(FxRateUnavailable):
        fx_file(jpy("934.10", "933.80", "9.34", "1500.00")).quote("JPY")


def test_exactly_one_percent_counts_as_agreeing(fx_file):
    # 990·1010은 중간값 1000에서 정확히 1% → 합의로 본다 (경계 포함)
    assert str(fx_file(usd("990.00", "1000.00", "1010.00")).quote("USD").rate) == "1000.00"


def test_zero_rate_is_not_a_source(fx_file):
    q = fx_file(jpy("0", "934.10", "933.80")).quote("JPY")
    assert (str(q.rate), q.sources_used) == ("933.95", 2)


def test_no_outlier_log_when_all_agree(fx_file):
    fx_file(usd("1385.20", "1386.00", "1384.80")).quote("USD")
    assert not [r for r in RECENT_LOGS if r["event"] == "fx_source_outlier"]


def test_outlier_log_fields(fx_file):
    fx_file(usd("1385.20", "1386.00", "13.85")).quote("USD")
    log = next(r for r in RECENT_LOGS if r["event"] == "fx_source_outlier")
    assert (log["currency"], log["median"], log["outliers"]) == ("USD", "1385.20", ["13.85"])


@pytest.mark.parametrize("rate,ok", [("300", True), ("3000", True), ("299.99", False), ("3000.01", False)])
def test_bounds_are_inclusive(tmp_path, rate, ok):
    path = tmp_path / "fx.json"
    path.write_text(json.dumps(jpy(rate, rate)))
    fx = FxRates(path, bounds=Settings().fx_rate_bounds)
    if ok:
        assert str(fx.quote("JPY").rate) == rate
    else:
        with pytest.raises(FxRateUnavailable, match="허용 범위"):
            fx.quote("JPY")


@pytest.mark.parametrize("decimals,ok", [(0, True), (4, True), (5, False), (-1, False)])
def test_decimals_range(fx_file, decimals, ok):
    data = {"USD": {"unit": 1, "decimals": decimals, "sources": {"a": "1385.20", "b": "1385.20"}}}
    if ok:
        assert fx_file(data).quote("USD").decimals == decimals
    else:
        with pytest.raises(FxRateUnavailable, match="자릿수"):
            fx_file(data).quote("USD")

import json

import pytest

from secure_fin_agent.ingest.fx import FxBuildError, build


def _write(d, sid, obs):
    (d / f"{sid}.json").write_text(json.dumps({"series_id": sid, "observations": [
        {"date": k, "value": v} for k, v in obs]}))


def test_latest_valid_values_and_cross_rate(tmp_path):
    _write(tmp_path, "DEXKOUS", [("2026-11-19", "1340.00"), ("2026-11-20", "1342.41"), ("2026-11-21", ".")])
    _write(tmp_path, "DEXJPUS", [("2026-11-19", "158.00"), ("2026-11-20", "158.76"), ("2026-11-21", ".")])
    r = build(tmp_path)
    assert (r["USD"]["fred"], r["USD"]["date"]) == ("1342.41", "2026-11-20")
    # 1342.41 / 158.76 * 100 = 845.559…
    assert (r["JPY"]["fred_cross"], r["JPY"]["date"], r["JPY"]["unit"]) == ("845.56", "2026-11-20", 100)


def test_cross_rate_uses_same_date_only(tmp_path):
    # 엔/달러가 20일에 결측이면, 원/달러 20일 값과 엔/달러 19일 값을 섞지 않고 19일끼리 계산
    _write(tmp_path, "DEXKOUS", [("2026-11-19", "1340.00"), ("2026-11-20", "1342.41")])
    _write(tmp_path, "DEXJPUS", [("2026-11-19", "158.00"), ("2026-11-20", ".")])
    r = build(tmp_path)
    assert r["USD"]["date"] == "2026-11-20"
    assert (r["JPY"]["date"], r["JPY"]["fred_cross"]) == ("2026-11-19", "848.10")


def test_no_valid_observation_fails(tmp_path):
    _write(tmp_path, "DEXKOUS", [("2026-11-20", ".")])
    _write(tmp_path, "DEXJPUS", [("2026-11-20", "158.76")])
    with pytest.raises(FxBuildError, match="DEXKOUS"):
        build(tmp_path)

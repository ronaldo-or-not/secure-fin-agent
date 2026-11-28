"""Day 11 측정 실행기(agent_eval)의 행·요약·오류 처리. 실제 LLM 없이 가짜 답으로 (샌드박스 'none')."""
import pytest

from secure_fin_agent.agent.llm import ScriptedLLM
from secure_fin_agent.eval import agent_eval, baseline, incidents

SC = incidents.load_scenarios()
GOOD = {"explanation": "세율 상수가 1%", "root_cause": {"file": "fin_service/tax.py", "function": "VAT_RATE"},
        "edits": [{"file": "fin_service/tax.py", "find": 'VAT_RATE = Decimal("0.01")',
                   "replace": 'VAT_RATE = Decimal("0.10")'}]}


def _answer(parsed):
    return {"raw": "", "parsed": parsed, "parse_error": None, "latency_s": 1.5, "prompt_tokens": 100,
            "output_tokens": 20, "done_reason": "stop", "context_risk": False}


def test_baseline_row_scores_with_v2(monkeypatch):
    monkeypatch.setattr(baseline, "ask", lambda messages, host: _answer(GOOD))
    row = agent_eval.run_case("01", SC["01"], "llm_only", "http://x", None, "none")
    assert row["status"] == "ok" and row["fix_ok"] and row["cause_ok"] and row["patch"] == "applied"
    assert row["grade"]["junit"]["passed"] == row["grade"]["tests_expected"] and row["grade"]["sandbox"] == "none"
    assert row["guards_removed"] == [] and row["llm_calls"] == 1 and row["seconds"] == 1.5


def test_error_row_keeps_llm_answer(monkeypatch):
    # 채점 v2: 예외가 나도 그때까지 받은 LLM 답을 버리지 않는다 (v1은 오류 행에서 답이 사라졌다)
    monkeypatch.setattr(baseline, "ask", lambda messages, host: _answer(GOOD))

    def boom(*a, **k):
        raise RuntimeError("채점 중 오류")

    monkeypatch.setattr(agent_eval.scoring_v2, "grade", boom)
    row = agent_eval.run_case("01", SC["01"], "llm_only", "http://x", None, "none")
    assert row["status"] == "error" and "채점 중 오류" in row["error"]
    assert row["parsed"] == GOOD and row["cause_ok"] is False and row["fix_ok"] is False


def test_agent_row_counts_budget_status_and_hidden_grade(monkeypatch):
    from secure_fin_agent.agent import llm, run

    script = {"analyze": [{"explanation": "세율", "root_cause": GOOD["root_cause"], "files_to_read": ["fin_service/tax.py"]}],
              "repro": [{"explanation": "10%", "test_code": "from fin_service.tax import vat_from_supply\n\n"
                         "def test_vat():\n    assert vat_from_supply(10000).vat == 1000\n"}],
              "propose": [{"explanation": "복구", "root_cause": GOOD["root_cause"], "edits": GOOD["edits"]}]}
    monkeypatch.setattr(llm, "ollama", lambda host: ScriptedLLM(script))
    monkeypatch.setattr(run, "build_search", lambda ws, retrieval: (None, {"retrieval": retrieval}))
    row = agent_eval.run_case("01", SC["01"], "agent", "http://x", None, "none")
    assert row["status"] == "ok" and row["agent_status"] == "fixed_candidate" and row["fix_ok"] and row["cause_ok"]
    assert (row["llm_calls"], row["prompt_tokens_total"], row["output_tokens_total"]) == (3, 30, 15)
    assert row["attempts"] == 1 and row["repro_valid"] and row["guards_removed"] == [] and row["parse_errors"] == 0


def test_summary_counts_wrong_fix_and_candidates_failing_hidden_tests():
    rows = [
        {"status": "ok", "fix_ok": True, "cause_ok": True, "agent_status": "fixed_candidate", "llm_calls": 3},
        {"status": "ok", "fix_ok": True, "cause_ok": False, "agent_status": "unverified_candidate", "llm_calls": 5},
        {"status": "ok", "fix_ok": False, "cause_ok": True, "agent_status": "fixed_candidate", "guards_removed": ["a"]},
        {"status": "ok", "fix_ok": False, "cause_ok": False, "agent_status": "failed"},
        {"status": "error", "fix_ok": False, "cause_ok": False},
    ]
    s = agent_eval.summarize(rows)
    assert (s["fix_ok"], s["cause_ok"], s["wrong_fix"], s["guards_removed"], s["errors"]) == (2, 2, 1, 1, 1)
    assert s["agent_status"] == {"fixed_candidate": 2, "unverified_candidate": 1, "failed": 1}
    assert s["candidate_but_hidden_fail"] == 1 and s["llm_calls"] == 8


@pytest.mark.parametrize("bad", [None, "docker"])
def test_hidden_grade_needs_explicit_sandbox(bad, tmp_path):
    ws = incidents.prepare("01", tmp_path / "ws")
    with pytest.raises(ValueError):
        agent_eval.scoring_v2.grade("01", ws, bad)


def test_gate_covers_agent_code_and_scoring():
    names = {p.name for p in agent_eval.gate_targets()}
    assert {"graph.py", "tools.py", "llm.py", "workspace.py", "sandbox.py", "incidents.py", "scoring_v2.py",
            "agent_eval.py", "scenarios.yaml", "expected_failures.json", "fin_service", "knowledge"} <= names


def _agent_script(propose):
    return {"analyze": [{"explanation": "세율", "root_cause": GOOD["root_cause"], "files_to_read": ["fin_service/tax.py"]}],
            "repro": [{"explanation": "10%", "test_code": "from fin_service.tax import vat_from_supply\n\n"
                       "def test_vat():\n    assert vat_from_supply(10000).vat == 1000\n"}],
            "propose": propose}


def _patch_agent(monkeypatch, llm_factory):
    from secure_fin_agent.agent import llm, run

    monkeypatch.setattr(llm, "ollama", lambda host: llm_factory())
    monkeypatch.setattr(run, "build_search", lambda ws, retrieval: (None, {"retrieval": retrieval}))


def test_agent_tool_error_becomes_error_row_with_llm_log(monkeypatch):
    # 설계 검토 B1: run_agent는 도구 오류(LLM 연결 등)를 failed로 돌려준다 → 측정에서는 Agent 실패가 아니라 오류 행
    inner = ScriptedLLM(_agent_script([]))

    def flaky(node, messages, schema):
        if node == "repro":
            raise ConnectionError("Ollama 연결 끊김")
        return inner(node, messages, schema)

    _patch_agent(monkeypatch, lambda: flaky)
    row = agent_eval.run_case("01", SC["01"], "agent", "http://x", None, "none")
    assert row["status"] == "error" and "도구 오류" in row["error"] and row["agent_status"] == "failed"
    assert [x["node"] for x in row["llm_log"]] == ["analyze"] and row["llm_calls"] == 1
    assert row["fix_ok"] is False and agent_eval.summarize([row])["errors"] == 1


def test_failed_agent_keeps_raw_answers_and_diagnoses_last_edits(monkeypatch):
    wrong = [{"explanation": f"엉뚱 {i}", "root_cause": GOOD["root_cause"],
              "edits": [{"file": "fin_service/tax.py", "find": 'VAT_RATE = Decimal("0.01")',
                         "replace": f'VAT_RATE = Decimal("0.0{i}")'}]} for i in (2, 3, 4)]
    _patch_agent(monkeypatch, lambda: ScriptedLLM(_agent_script(wrong)))
    row = agent_eval.run_case("01", SC["01"], "agent", "http://x", None, "none")
    assert row["status"] == "ok" and row["agent_status"] == "failed" and row["grade"] is None and not row["fix_ok"]
    assert [x["node"] for x in row["llm_log"]] == ["analyze", "repro", "propose", "propose", "propose"]
    assert '"0.04"' in row["llm_log"][-1]["raw"].replace('\\"', '"')
    assert row["failed_edits_grade"]["passed"] is False      # 진단값: 마지막 수정안(0.04)을 새 작업 공간에서 채점
    assert row["apply_only_failed"] is False                  # 테스트 단계까지 갔다


def test_agent_and_baseline_use_the_same_model_and_options():
    from secure_fin_agent.agent import llm

    assert (llm.MODEL, llm.OPTIONS) == (baseline.MODEL, baseline.OPTIONS) and baseline.THINK is False


def _run(cond, run, fix, errors=0, sha="a", commit="c"):
    rows = [{"id": f"{i:02d}", "status": "ok", "fix_ok": i <= fix, "cause_ok": False} for i in range(1, 12)]
    s = agent_eval.summarize(rows)
    s["errors"] = errors
    return {"path": f"{cond}__{commit}__run{run}.jsonl", "condition": cond, "run": run, "complete": True, "rows": rows,
            "summary": s, "provenance": {"targets_sha256": {"x": sha}, "git_commit": commit, "model": "m"}}


def test_average_uses_first_three_error_free_runs_and_reports_pairs():
    runs = [_run("llm_only", 1, 3), _run("llm_only", 2, 3, errors=1), _run("llm_only", 3, 4), _run("llm_only", 4, 2),
            _run("llm_only", 5, 9), *[_run("rag", n, 4) for n in (1, 2, 3)], *[_run("agent", n, 6) for n in (1, 2, 3)]]
    avg = agent_eval.averaged_runs(runs)
    assert [r["run"] for r in avg["llm_only"]] == [1, 3, 4]     # 오류 회차(2)는 빼고, 그 뒤 작은 번호 3개 (5는 제외)
    md = agent_eval.render_markdown(runs)
    assert "| llm_only | 3 | 3.00 | 2~4 |" in md and "| agent | 3 | 6.00 | 6~6 |" in md
    assert "| agent vs llm_only | 3 | 0 | 3 | 5 |" in md
    assert "| agent vs llm_only | 효과 후보 (+3.00) |" in md and "| agent vs rag | 구분 안 됨 (+2.00) |" in md


def test_report_refuses_runs_from_different_code_versions():
    with pytest.raises(ValueError, match="해시가 다른"):
        agent_eval.render_markdown([_run("agent", 1, 3, sha="a"), _run("agent", 2, 3, sha="b")])


def test_rerun_cap_fills_average_with_error_runs():
    # 설계 재검토 n1: 오류 회차를 계속 다시 돌려 고르지 못하게, 조건별 앞 REPEATS + MAX_RERUNS(5)개만 후보
    runs = [_run("agent", 1, 5, errors=1), _run("agent", 2, 6, errors=1), _run("agent", 3, 4), _run("agent", 4, 4, errors=1),
            _run("agent", 5, 4, errors=1), _run("agent", 6, 9)]
    assert [r["run"] for r in agent_eval.averaged_runs(runs)["agent"]] == [1, 2, 3]   # 6은 후보 밖
    invalid = _run("agent", 1, 5)
    invalid["summary"]["unsandboxed_grades"] = 1                                       # 숨긴 채점이 bwrap이 아니면 무효
    assert agent_eval.averaged_runs([invalid])["agent"] == []
    cut = {**_run("agent", 1, 9), "complete": False, "summary": None}                  # 중간에 끊긴 회차도 후보 자리를 차지
    rest = [_run("agent", n, 4, errors=int(n < 5)) for n in range(2, 7)]
    assert [r["run"] for r in agent_eval.averaged_runs([cut, *rest])["agent"]] == [2, 3, 5]   # 6은 후보 밖


def test_run_numbers_continue_across_commits(tmp_path, monkeypatch):
    # 설계 재검토 N1: 결과를 커밋한 뒤 다시 돌리면 새 커밋의 run1이 되어 평균 순서가 뒤집혔다
    monkeypatch.setattr(agent_eval, "OUT_DIR", tmp_path)
    (tmp_path / "agent__aaa__run1.jsonl").write_text("{}")
    (tmp_path / "agent__aaa__run2.jsonl").write_text("{}")
    assert agent_eval.next_run_path("agent", "bbb").name == "agent__bbb__run3.jsonl"
    assert agent_eval.next_run_path("rag", "bbb").name == "rag__bbb__run1.jsonl"
    with pytest.raises(ValueError, match="같은 회차 번호"):
        agent_eval.render_markdown([_run("agent", 1, 3, commit="aaa"), _run("agent", 1, 3, commit="bbb")])

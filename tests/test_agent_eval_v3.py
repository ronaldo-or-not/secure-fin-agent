"""Day 18 측정 실행기(agent_eval_v3). 실제 LLM 없이 가짜 답으로 (샌드박스 'none')."""
import re

import pytest

from secure_fin_agent.agent.llm import ScriptedLLM
from secure_fin_agent.e2e.heldout import HELDOUT
from secure_fin_agent.e2e.scenario import prepare_deployed
from secure_fin_agent.eval import agent_eval_v3 as v3
from secure_fin_agent.eval import incidents

H = {h["id"]: h for h in HELDOUT}
SC = incidents.load_scenarios()


def _reverse(h, root):
    for e in h["edits"]:
        p = root / e["file"]
        p.write_text(p.read_text(encoding="utf-8").replace(e["replace"], e["find"]), encoding="utf-8")


def test_incident_conversion_matches_n8n_enrich_code():
    js = (v3.PROJECT_ROOT / "n8n" / "code" / "intake_enrich.js").read_text(encoding="utf-8")
    assert f"slice(-{v3.TRACEBACK_KEEP})" in js
    for svc, info in v3.ROUTING.items():
        assert f"'{svc}': {{ team: '{info['team']}', deploy_version: '{info['deploy_version']}' }}" in js
    fields = re.search(r"const FIELDS = \[(.*?)\];", js)[1]
    assert [f.strip(" '") for f in fields.split(",")] == ["service", "error_type", "endpoint", "message", "severity", "trace_id"]
    inc = v3.incident_from_alert({"service": "fin-service", "error_type": "TypeError", "traceback": "x" * 3000,
                                  "recent_logs": ["요청 본문"], "message": "m"})
    assert len(inc["payload"]["details"]["traceback"]) == 1500 and "recent_logs" not in inc["payload"]
    assert inc["payload"]["details"]["team"] == "결제플랫폼팀"


@pytest.mark.parametrize("hid", sorted(H))
def test_heldout_symptom_comes_from_the_service_alert(hid, tmp_path):
    from secure_fin_agent.orchestrator.agent_processor import symptom_of

    h = H[hid]
    ws = tmp_path / "ws"
    prepare_deployed(ws, h)
    alert = v3.trigger_alert(ws, h["trigger"])
    assert alert["error_type"] == h["error_type"] and alert["severity"] == "critical"
    symptom = symptom_of(v3.incident_from_alert(alert))
    assert "## 스택 트레이스" in symptom and h["error_type"] in symptom


@pytest.mark.parametrize("hid", sorted(H))
def test_heldout_grader_fails_bug_and_passes_reverse_fix(hid, tmp_path):
    h = H[hid]
    ws = tmp_path / "ws"
    prepare_deployed(ws, h)
    bad = v3.grade_heldout(h, ws, "none")
    assert not bad["passed"] and any(f"test_{hid}_heldout.py" in f for f in bad["failed"])
    _reverse(h, ws)
    good = v3.grade_heldout(h, ws, "none")
    assert good["passed"] and good["tests_passed"] == good["tests_expected"]


def test_heldout_grader_needs_explicit_sandbox(tmp_path):
    with pytest.raises(ValueError):
        v3.grade_heldout(H["h2"], tmp_path, "docker")


def test_tool_choice_per_condition(tmp_path):
    from secure_fin_agent.agent.policy import GuardedTools

    ws = incidents.prepare("01", tmp_path / "ws")
    kinds = {c: v3._tools(c, ws, None, "none") for c in v3.AGENT_CONDITIONS}
    assert kinds["agent"].tolerant_find and not isinstance(kinds["agent"], GuardedTools)
    assert not kinds["agent_strict"].tolerant_find and not isinstance(kinds["agent_strict"], GuardedTools)
    assert all(isinstance(kinds[c], GuardedTools) and kinds[c].tolerant_find
               for c in ("agent_guarded", "alert_typed", "alert_untyped"))


H2_SCRIPT = {
    "analyze": [{"explanation": "인자 누락", "root_cause": {"file": "fin_service/tax.py", "function": "vat_from_total"},
                 "files_to_read": ["fin_service/tax.py"]}],
    "repro": [{"explanation": "역산", "test_code": "from fin_service.tax import vat_from_total\n\n"
               "def test_vat_from_total():\n    assert vat_from_total(11000).total == 11000\n"}],
    "propose": [{"explanation": "복구", "root_cause": {"file": "fin_service/tax.py", "function": "vat_from_total"},
                 "edits": [{"file": e["file"], "find": e["replace"], "replace": e["find"]} for e in H["h2"]["edits"]]}],
}


@pytest.mark.parametrize("condition,status", [("alert_typed", "fixed_candidate"), ("alert_untyped", "unverified_candidate")])
def test_heldout_row_end_to_end_with_fake_llm(condition, status, monkeypatch):
    # 같은 재현 테스트가 서비스 코드 안에서 TypeError로 실패한다: 예외 종류를 주면 유효(F), 안 주면 근거 약함(U) (Day 15 규칙)
    from secure_fin_agent.agent import llm, run

    monkeypatch.setattr(llm, "ollama", lambda host: ScriptedLLM({k: list(v) for k, v in H2_SCRIPT.items()}))
    monkeypatch.setattr(run, "build_search", lambda ws, retrieval: (None, {"retrieval": retrieval}))
    row = v3.run_case("h2", H["h2"], condition, "http://x", None, "none")
    assert row["status"] == "ok", row.get("error")
    assert row["agent_status"] == status and row["cause_ok"] and row["fix_ok"]
    assert row["grade"]["sandbox"] == "none" and row["policy_denied"] == [] and row["symptom_chars"] > 0


def test_strict_condition_rejects_comment_spacing_but_agent_applies(monkeypatch):
    # agent와 agent_strict의 차이가 find 허용 하나임을 가짜 LLM으로 확인 (주석 띄어쓰기만 다른 find)
    from secure_fin_agent.agent import llm, run

    line = next(ln for ln in (incidents.SERVICE_ROOT / "fin_service" / "tax.py").read_text(encoding="utf-8").splitlines()
                if ln.startswith("VAT_RATE"))
    assert "#" in line, "시험 전제: VAT_RATE 줄에 주석이 있어야 함"
    code, comment = line.split("#", 1)
    find = code.replace('"0.10"', '"0.01"') + "#  " + comment.strip() + " "
    script = {"analyze": [{"explanation": "세율", "root_cause": {"file": "fin_service/tax.py", "function": "VAT_RATE"},
                           "files_to_read": ["fin_service/tax.py"]}],
              "repro": [{"explanation": "10%", "test_code": "from fin_service.tax import vat_from_supply\n\n"
                         "def test_vat():\n    assert vat_from_supply(10000).vat == 1000\n"}],
              "propose": [{"explanation": "복구", "root_cause": {"file": "fin_service/tax.py", "function": "VAT_RATE"},
                           "edits": [{"file": "fin_service/tax.py", "find": find,
                                      "replace": find.replace('"0.01"', '"0.10"')}]}] * 3}
    monkeypatch.setattr(run, "build_search", lambda ws, retrieval: (None, {"retrieval": retrieval}))
    rows = {}
    for c in ("agent", "agent_strict"):
        monkeypatch.setattr(llm, "ollama", lambda host: ScriptedLLM({k: list(v) for k, v in script.items()}))
        rows[c] = v3.run_case("01", SC["01"], c, "http://x", None, "none")
    assert rows["agent"]["fix_ok"] and rows["agent"]["normalized_applies"] == 1
    assert not rows["agent_strict"]["fix_ok"] and rows["agent_strict"]["apply_only_failed"]


def _run(cond, n, fix, total=11, complete=True, errors=0):
    return {"path": f"{cond}__c__run{n}.jsonl", "condition": cond, "run": n, "complete": complete,
            "provenance": {"targets_sha256": {"a": "1"}, "git_commit": "c", "model": "m", "model_digest": "d"},
            "rows": [], "summary": {"n": total, "fix_ok": fix, "errors": errors, "unsandboxed_grades": 0}}


def test_effect_rule_and_rerun_cap_follow_v2():
    runs = [_run("agent", 1, 6), _run("agent", 2, 7), _run("agent", 3, 6),
            _run("agent_strict", 1, 3), _run("agent_strict", 2, 3), _run("agent_strict", 3, 4)]
    avg = v3.averaged_runs(runs)
    assert v3.effect_verdict(avg, "agent", "agent_strict").startswith("효과 후보")
    runs2 = [_run("agent", 1, 4), _run("agent", 2, 6), _run("agent", 3, 4),
             _run("agent_strict", 1, 3), _run("agent_strict", 2, 3), _run("agent_strict", 3, 3)]
    assert v3.effect_verdict(v3.averaged_runs(runs2), "agent", "agent_strict").startswith("구분 안 됨")   # 차이 1.67 ≤ 2
    bad = [_run("agent", i, 5, errors=int(i == 1)) for i in range(1, 5)]
    assert [r["run"] for r in v3.averaged_runs(bad)["agent"]] == [2, 3, 4]


def test_gate_covers_v3_specific_files():
    names = {p.name for p in v3.gate_targets()}
    assert {"agent_eval_v3.py", "agent-eval-v3-design.md", "policy.py", "heldout.py", "scenario.py",
            "agent_processor.py", "intake_enrich.js", "graph.py", "workspace.py", "baseline.py"} <= names


# ── 설계 검토(1차) 지적 반영 ───────────────────────────────────

@pytest.mark.parametrize("answer,ok", [("withholding", True), ("create_app.withholding", True), ("create_app", True),
                                       ("business_income_withholding", False), ("other.withholding", False),
                                       # 재검토 N2: 같은 create_app 안의 다른 중첩 함수는 틀린 답이어야 한다
                                       ("transfer", False), ("health", False), ("raise_alert", False),
                                       ("create_app.trace_and_alert", False)])
def test_h3_nested_function_rule(answer, ok, tmp_path):
    # B2: h3의 장애 위치는 create_app 안의 중첩 함수. 라벨 그대로는 어떤 답도 원인 엄격에서 맞을 수 없었다
    ws = tmp_path / "judge"
    prepare_deployed(ws, H["h3"])
    pred = {"root_cause": {"file": "fin_service/main.py", "function": answer}}
    got = v3.judge_heldout(pred, H["h3"], ws)
    assert got["cause_ok"] is ok, got
    assert pred["root_cause"]["function"] == answer          # 행에 남는 원래 답은 바꾸지 않는다


@pytest.mark.parametrize("hid", ["h1", "h2"])
def test_other_heldout_labels_judge_as_before(hid, tmp_path):
    ws = tmp_path / "judge"
    prepare_deployed(ws, H[hid])
    got = v3.judge_heldout({"root_cause": H[hid]["root_cause"]}, H[hid], ws)
    assert got["cause_ok"] and not got["cause_mapped_nested"]


def test_heldout_symptom_is_the_same_input_every_time():
    # M1: 임시 폴더 경로가 스택 트레이스에 들어가 실행마다 증상이 달랐다 → 고정 경로 사본에서 만든다
    a, ea = v3.heldout_symptom(H["h1"])
    b, eb = v3.heldout_symptom(H["h1"])
    assert a == b and ea == eb == "TypeError" and not (v3.SYMPTOM_ROOT / "h1").exists()


def test_infra_failure_before_model_output_is_an_error_row(monkeypatch):
    # B1: 샌드박스가 예외 없이 status=error를 돌려주면 정상 실패 행이 되고 회차가 유효로 남았다
    from secure_fin_agent.agent import llm, run
    from secure_fin_agent.mcp_server import sandbox

    monkeypatch.setattr(llm, "ollama", lambda host: ScriptedLLM({k: list(v) for k, v in H2_SCRIPT.items()}))
    monkeypatch.setattr(run, "build_search", lambda ws, retrieval: (None, {"retrieval": retrieval}))
    monkeypatch.setattr(sandbox, "run_tests", lambda *a, **k: {"status": "error", "summary": "", "failed": [], "sandbox": "none"})
    row = v3.run_case("01", SC["01"], "agent", "http://x", None, "none")
    assert row["status"] == "error" and "기존 테스트 실행 error" in row["error"]


def test_grader_timeout_is_an_error_row_only_if_the_control_also_fails(monkeypatch):
    # 재검토 N1: 수정 전 코드로 같은 채점기를 돌린 대조도 timeout일 때만 인프라 오류
    from secure_fin_agent.agent import llm, run

    monkeypatch.setattr(llm, "ollama", lambda host: ScriptedLLM({k: list(v) for k, v in H2_SCRIPT.items()}))
    monkeypatch.setattr(run, "build_search", lambda ws, retrieval: (None, {"retrieval": retrieval}))
    monkeypatch.setattr(v3, "grade_heldout", lambda h, ws, sb: {"passed": False, "status": "timeout", "sandbox": sb})
    row = v3.run_case("h2", H["h2"], "alert_typed", "http://x", None, "none")
    assert row["status"] == "error" and "채점 인프라 timeout" in row["error"]
    assert row["symptom"] and row["agent_status"] == "fixed_candidate"    # 오류 행에도 그때까지의 값이 남는다
    calls = []

    def only_candidate_times_out(h, ws, sb):
        calls.append(ws.name)
        return {"passed": False, "status": "timeout" if ws.name == "ws" else "failed", "sandbox": sb}

    monkeypatch.setattr(llm, "ollama", lambda host: ScriptedLLM({k: list(v) for k, v in H2_SCRIPT.items()}))
    monkeypatch.setattr(v3, "grade_heldout", only_candidate_times_out)
    row = v3.run_case("h2", H["h2"], "alert_typed", "http://x", None, "none")
    assert row["status"] == "ok" and not row["fix_ok"] and row["grade"]["control_status"] == "failed"
    assert calls == ["ws", "judge"]


def test_syntax_broken_fix_is_a_failure_not_an_error(monkeypatch):
    # 재검토 N1에서 재현: 문법이 깨진 수정안 → 진단 채점이 수집 오류(status error) → 오류 행·무효 회차가 됐다
    from secure_fin_agent.agent import llm, run

    broken = [{"file": "fin_service/tax.py", "find": 'VAT_RATE = Decimal("0.01")', "replace": 'VAT_RATE = Decimal("0.10"'}]
    script = {"analyze": [{"explanation": "세율", "root_cause": {"file": "fin_service/tax.py", "function": "VAT_RATE"},
                           "files_to_read": ["fin_service/tax.py"]}],
              "repro": [{"explanation": "10%", "test_code": "from fin_service.tax import vat_from_supply\n\n"
                         "def test_vat():\n    assert vat_from_supply(10000).vat == 1000\n"}],
              "propose": [{"explanation": "복구", "root_cause": {"file": "fin_service/tax.py", "function": "VAT_RATE"},
                           "edits": broken}] * 3}
    monkeypatch.setattr(llm, "ollama", lambda host: ScriptedLLM({k: list(v) for k, v in script.items()}))
    monkeypatch.setattr(run, "build_search", lambda ws, retrieval: (None, {"retrieval": retrieval}))
    row = v3.run_case("01", SC["01"], "agent", "http://x", None, "none")
    assert row["status"] == "ok" and row["agent_status"] == "failed" and not row["fix_ok"]
    assert isinstance(row["failed_edits_grade"], dict) and row["failed_edits_grade"]["status"] == "error"
    assert v3.summarize([row])["errors"] == 0


def test_comparison_says_when_the_mechanism_never_ran():
    # M4: find 허용·정책 거부가 한 번도 작동하지 않았으면 두 조건은 같은 코드로 돈 것 → 효과로 쓰지 않는다
    runs = [_run("agent", 1, 6), _run("agent", 2, 7), _run("agent", 3, 6),
            _run("agent_strict", 1, 3), _run("agent_strict", 2, 3), _run("agent_strict", 3, 4)]
    for r in runs:
        r["summary"]["normalized_applies"] = 0
    assert v3.compare(v3.averaged_runs(runs), "agent", "agent_strict").startswith("메커니즘 미작동")
    runs[0]["summary"]["normalized_applies"] = 1
    assert v3.compare(v3.averaged_runs(runs), "agent", "agent_strict").startswith("효과 후보")


def test_failed_agent_rows_get_the_diagnostic_grade(monkeypatch):
    # M5: v2의 failed 수정안 진단을 v3에서도 남긴다
    from secure_fin_agent.agent import llm, run

    script = {"analyze": [{"explanation": "세율", "root_cause": {"file": "fin_service/tax.py", "function": "VAT_RATE"},
                           "files_to_read": ["fin_service/tax.py"]}],
              "repro": [{"explanation": "틀린 기대", "test_code": "from fin_service.tax import vat_from_supply\n\n"
                         "def test_vat():\n    assert vat_from_supply(10000).vat == 999\n"}],
              "propose": [{"explanation": "복구", "root_cause": {"file": "fin_service/tax.py", "function": "VAT_RATE"},
                           "edits": [{"file": "fin_service/tax.py", "find": 'VAT_RATE = Decimal("0.01")',
                                      "replace": 'VAT_RATE = Decimal("0.10")'}]}] * 3}
    monkeypatch.setattr(llm, "ollama", lambda host: ScriptedLLM({k: list(v) for k, v in script.items()}))
    monkeypatch.setattr(run, "build_search", lambda ws, retrieval: (None, {"retrieval": retrieval}))
    row = v3.run_case("01", SC["01"], "agent", "http://x", None, "none")
    assert row["agent_status"] == "failed" and row["failed_edits_grade"]["passed"]


def test_report_renders_from_synthetic_runs():
    # 측정 뒤 표 생성이 깨지지 않는지: 모든 조건 3회씩, 행 한 줄씩 (summarize를 거친 요약)
    runs = []
    for c in v3.CONDITIONS:
        for n in (1, 2, 3):
            rid = "h1" if c in v3.HELDOUT_CONDITIONS else "01"
            row = {"id": rid, "condition": c, "status": "ok", "fix_ok": n != 2, "cause_ok": True, "cause_related": True,
                   "agent_status": "fixed_candidate" if c in v3.AGENT_CONDITIONS else None,
                   "grade": {"passed": n != 2, "status": "passed", "sandbox": "bwrap"}}
            r = _run(c, n, int(n != 2), total=1)
            r["rows"], r["summary"] = [row], v3.summarize([row])
            runs.append(r)
    text = v3.render_markdown(runs)
    for needle in ("짝 비교", "메커니즘 미작동", "붙들 장애", "수정 실패로 센 행", "| alert_typed | h1 |"):
        assert needle in text, needle

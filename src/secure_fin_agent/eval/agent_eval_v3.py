"""[서버] Day 18 Agent 재측정 (v3). 3주차 그래프·도구 변경 뒤 한 번만 잰다. 설계: docs/agent-eval-v3-design.md

    python -m secure_fin_agent.eval.agent_eval_v3 run <조건>     # 시나리오 11개(또는 붙들 장애 3개) 1회 (관문 통과 필요)
    python -m secure_fin_agent.eval.agent_eval_v3 run-all       # 모든 조건 × REPEATS회, 회차마다 조건을 번갈아
    python -m secure_fin_agent.eval.agent_eval_v3 report        # docs/agent-eval-v3.md 표 생성

조건 (측정 전에 고정)
- 시나리오 11개 (Day 11과 같은 증상·정답·채점 v2)
  llm_only, rag: Day 7 기준선과 같은 프롬프트·호출. 수정안 적용은 Agent와 같은 위치 찾기(find 허용)
  agent: 지금 그래프 + AgentTools (find 허용 켬, 재현 다시 쓰기 끔 = 기본값). Day 11 agent 조건과 같은 도구 구성
  agent_strict: agent와 같고 find 허용만 끔 → find 허용의 효과를 따로 본다
  agent_guarded: agent와 같고 정책 계층(GuardedTools, 운영 실행기와 같음)
- 붙들 장애 3개 (e2e/heldout.py, Day 15 커밋에 고정): 운영 경로처럼 서비스가 낸 알림 → n8n 보강과 같은 변환 → 실행기와 같은 증상
  alert_typed: 알림의 예외 종류를 Agent에 넘김 (Day 15: 같은 예외로 서비스 코드 안에서 실패하는 재현 테스트도 유효 + 재현 프롬프트 한 줄)
  alert_untyped: 넘기지 않음 → "예외 종류 전달(규칙 + 프롬프트 한 줄)"의 효과. 규칙만의 효과는 분리하지 못한다 (설계 검토 M2)
  둘 다 GuardedTools. 채점: 원래 테스트 전체 + '장애 요청이 200'인 숨긴 테스트를 bwrap에서
모든 조건이 같은 모델·옵션이다. 행·회차 형식, 무효 회차·재실행 상한·평균 규칙은 v2(agent_eval.py)와 같다.
"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from secure_fin_agent.config import PROJECT_ROOT, load_settings
from secure_fin_agent.eval import agent_eval as v2
from secure_fin_agent.eval import baseline, incidents, scoring_v2

SCENARIO_CONDITIONS = ("llm_only", "rag", "agent", "agent_strict", "agent_guarded")
HELDOUT_CONDITIONS = ("alert_typed", "alert_untyped")
CONDITIONS = SCENARIO_CONDITIONS + HELDOUT_CONDITIONS
AGENT_CONDITIONS = ("agent", "agent_strict", "agent_guarded") + HELDOUT_CONDITIONS
REPEATS = v2.REPEATS
MAX_RERUNS = v2.MAX_RERUNS
MAX_ATTEMPTS = v2.MAX_ATTEMPTS
OUT_DIR = PROJECT_ROOT / "data" / "eval" / "agent_v3"
DOC = PROJECT_ROOT / "docs" / "agent-eval-v3.md"
DESIGN_DOC = PROJECT_ROOT / "docs" / "agent-eval-v3-design.md"
BEGIN, END = v2.BEGIN, v2.END
CANDIDATES = v2.CANDIDATES
TRACEBACK_KEEP = 1500     # n8n/code/intake_enrich.js와 같은 길이 (tests/test_agent_eval_v3.py가 대조)
ROUTING = {"fin-service": {"team": "결제플랫폼팀", "deploy_version": "v1.4.2"}}   # intake_enrich.js의 라우팅 표


def gate_targets() -> list[Path]:
    src = PROJECT_ROOT / "src" / "secure_fin_agent"
    return [*v2.gate_targets(), Path(__file__), DESIGN_DOC, src / "agent" / "policy.py", src / "e2e" / "heldout.py",
            src / "e2e" / "scenario.py", src / "orchestrator" / "agent_processor.py", PROJECT_ROOT / "n8n" / "code" / "intake_enrich.js",
            src / "orchestrator" / "app.py", src / "config.py", src / "eval" / "metrics.py",
            PROJECT_ROOT / "tests" / "test_agent_eval_v3.py"]


# ── 붙들 장애: 알림 → 증상, 채점 ──────────────────────────────────

_CALL = """
import json, sys
root, method, path, body = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.path.insert(0, root)
from fastapi.testclient import TestClient
from fin_service.main import create_app
alerts = []
r = TestClient(create_app(alert_sender=alerts.append)).request(method, path, json=body)
print(json.dumps({"status": r.status_code, "alerts": alerts}, ensure_ascii=False))
"""


def trigger_alert(root: Path, trigger: dict) -> dict:
    """장애가 든 배포 코드에 장애 요청을 보내고 서비스가 낸 알림을 받는다. 우리가 주입한 코드라 격리 없이 돌린다 (Agent 코드 아님).
    바이트코드 파일을 쓰지 않는다 (작업 공간에 추적되지 않는 파일을 남기지 않게, 설계 검토 M1)."""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run([sys.executable, "-c", _CALL, str(root), trigger["method"], trigger["path"],
                          json.dumps(trigger["json"])], capture_output=True, text=True, check=True, cwd=Path(root).parent,
                         timeout=120, env=env).stdout.strip().splitlines()[-1]
    got = json.loads(out)
    if got["status"] != 500 or len(got["alerts"]) != 1:
        raise RuntimeError(f"장애 요청이 알림 하나를 내지 않음: {got['status']}, 알림 {len(got['alerts'])}개")
    return got["alerts"][0]


SYMPTOM_ROOT = Path(tempfile.gettempdir()) / "sfa-heldout-symptom"


def heldout_symptom(h: dict) -> tuple[str, str]:
    """붙들 장애의 증상과 알림의 예외 종류. 고정 경로의 배포 사본에서 장애를 낸다 → 스택 트레이스의 경로가 실행마다 같다
    (임시 폴더면 경로가 매번 달라 입력이 달라졌다: 설계 검토 M1). Agent 작업 공간과는 따로 만든다."""
    from secure_fin_agent.e2e.scenario import prepare_deployed
    from secure_fin_agent.orchestrator.agent_processor import symptom_of

    root = SYMPTOM_ROOT / h["id"]
    shutil.rmtree(root, ignore_errors=True)
    root.parent.mkdir(parents=True, exist_ok=True)
    prepare_deployed(root, h)
    try:
        alert = trigger_alert(root, h["trigger"])
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return symptom_of(incident_from_alert(alert)), alert["error_type"]


def incident_from_alert(alert: dict) -> dict:
    """n8n intake_enrich.js와 같은 변환 (필드 선택, 라우팅 정보, 스택 트레이스 끝 1500자)."""
    inc = {k: alert[k] for k in ("service", "error_type", "endpoint", "message", "severity", "trace_id")
           if alert.get(k) is not None}
    inc["details"] = {**(alert.get("details") or {}), **ROUTING.get(alert.get("service"), {"team": "미지정"})}
    tb = alert.get("traceback") or inc["details"].get("traceback")
    if tb:
        inc["details"]["traceback"] = str(tb)[-TRACEBACK_KEEP:]
    return {"payload": inc, "duplicates": 0}


def heldout_test(h: dict) -> str:
    t = h["trigger"]
    return ("from fastapi.testclient import TestClient\n\nfrom fin_service.main import create_app\n\n\n"
            f"def test_{h['id']}_incident_request_succeeds():\n"
            "    alerts = []\n"
            f"    r = TestClient(create_app(alert_sender=alerts.append)).request({t['method']!r}, {t['path']!r}, json={t['json']!r})\n"
            "    assert r.status_code == 200 and alerts == []\n")


def grade_heldout(h: dict, workspace: Path, sandbox: str) -> dict:
    """원래 테스트 전체 + 장애 요청 200을 bwrap에서. 통과 수도 대조한다 (grade_dev와 같은 방식)."""
    from secure_fin_agent.mcp_server.sandbox import run_tests

    if sandbox not in ("bwrap", "none"):
        raise ValueError(f"샌드박스를 명시해야 함: {sandbox!r}")
    expected = incidents.expected_test_count() + 1
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "svc"
        shutil.copytree(incidents.SERVICE_ROOT, target, ignore=incidents.WORKSPACE_IGNORE)
        shutil.rmtree(target / "fin_service")
        shutil.copytree(Path(workspace) / "fin_service", target / "fin_service", ignore=incidents.WORKSPACE_IGNORE)
        (target / "tests" / f"test_{h['id']}_heldout.py").write_text(heldout_test(h), encoding="utf-8")
        out = run_tests(target, backend=sandbox, junit=True)
    junit = out.get("junit") or {}
    passed = (out["status"] == "passed" and junit.get("passed") == expected
              and not junit.get("failures") and not junit.get("errors"))
    status = out["status"]
    if status == "passed" and not passed:
        status = "incomplete"   # 종료 코드 0인데 junit 개수가 다름 (scoring_v2.grade와 같은 규칙)
    return {"passed": passed, "status": status, "tests_passed": junit.get("passed"), "tests_expected": expected,
            "failed": out.get("failed", []), "sandbox": out.get("sandbox", sandbox)}


INFRA_STATUSES = ("error", "timeout")


def _check_grade(grade: dict | None, control) -> dict | None:
    """후보 채점이 error·timeout이면 수정 전 코드로 같은 채점기를 한 번 더 돌려 대조한다 (설계 재검토 N1).
    대조 실행도 error·timeout이면 인프라 문제 → 오류 행(그 회차 무효, 다시 돌림). 대조 실행이 정상(실패 또는 통과)이면
    수정안이 만든 실패(문법 오류로 수집 실패, 멈추는 코드 등)이므로 수정 실패로 둔다 — v2 규칙 "모델 답 때문에 생긴 실패는 실패"."""
    if grade is not None and grade.get("status") in INFRA_STATUSES:
        ctl = control()
        grade["control_status"] = ctl.get("status")
        if ctl.get("status") in INFRA_STATUSES:
            raise v2.AgentToolError(f"채점 인프라 {grade['status']} (수정 전 코드 대조도 {ctl.get('status')})")
    return grade


def _diag_grade(fn) -> dict | str:
    """진단 채점(주 지표 아님)은 예외를 내지 않는다. 회차를 무효로 만들지 않고 상태만 남긴다 (설계 재검토 N1)."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        return f"진단 채점 예외: {type(e).__name__}: {str(e)[:200]}"


def _edited_nested(h: dict, workspace: Path) -> dict[str, tuple[str, str]]:
    """장애 주입이 바꾼 줄을 감싸는 중첩 함수: {파일: (바깥 최상위 함수, 안쪽 함수)} (v1 module_names와 같은 방식: 정답에서 계산)."""
    out = {}
    for e in h["edits"]:
        path = Path(workspace) / e["file"]
        text = path.read_text(encoding="utf-8")
        if e["replace"] not in text:
            continue
        line = text[:text.index(e["replace"])].count("\n") + 1
        tree = ast.parse(text)
        for top in tree.body:
            if not isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) or not (top.lineno <= line <= top.end_lineno):
                continue
            inner = [n for n in ast.walk(top) if n is not top and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and n.lineno <= line <= n.end_lineno]
            if inner:
                innermost = max(inner, key=lambda n: n.lineno)
                out[e["file"]] = (top.name, innermost.name)
    return out


def judge_heldout(pred: dict | None, h: dict, workspace: Path) -> dict:
    """붙들 장애 원인 판정. 채점 v2 + 중첩 함수 규칙 (측정 전에 정함, 설계 검토 B2·재검토 N2):
    장애 주입이 바꾼 줄이 최상위 함수 안의 중첩 함수 안에 있으면, 그 중첩 함수 이름(`안` 또는 `바깥.안`)을 답한 경우에만 바깥 함수로
    바꿔 판정한다. 같은 바깥 함수 안의 다른 중첩 함수 이름은 바꾸지 않는다 (틀린 답). 바깥 함수 이름만 답하면 청크 단위 채점 v2대로 맞음.
    h3: 장애 위치 withholding은 create_app 안의 중첩 함수라 청크 단위로는 create_app이고, 라벨 그대로는 어떤 답도 맞을 수 없었다."""
    import copy
    pred = copy.deepcopy(pred)
    rc = (pred or {}).get("root_cause") or {}
    file, func = str(rc.get("file") or ""), str(rc.get("function") or "")
    nested = _edited_nested(h, workspace).get(file)
    if nested and func:
        outer, inner = nested
        parts = func.split(".")
        if (len(parts) == 1 and parts[0] == inner) or (len(parts) == 2 and parts == [outer, inner]):
            rc["function"] = outer
    out = scoring_v2.judge_cause(pred, h, workspace)
    out["cause_mapped_nested"] = bool(rc) and rc.get("function") != func
    return out


# ── 한 행 ────────────────────────────────────────────────────

def _tools(kind: str, ws: Path, index, sandbox: str):
    from secure_fin_agent.agent.policy import GuardedTools
    from secure_fin_agent.agent.tools import AgentTools

    cls = GuardedTools if kind in ("agent_guarded", *HELDOUT_CONDITIONS) else AgentTools
    return cls(ws, search=index, sandbox_backend=sandbox, allow_unsandboxed=sandbox == "none",
               tolerant_find=kind != "agent_strict")


def _agent_row(row: dict, condition: str, symptom: str, ws: Path, host: str, sandbox: str,
               expected_error: str | None) -> dict:
    from secure_fin_agent.agent.graph import run_agent
    from secure_fin_agent.agent.llm import NUM_CTX, NUM_PREDICT, ollama
    from secure_fin_agent.agent.run import build_search

    row["llm_log"] = log = []
    index, row["index"] = build_search(ws, "vector")
    tools = _tools(condition, ws, index, sandbox)
    t = time.perf_counter()
    result = run_agent(symptom, v2._recording(ollama(host), log), tools, max_attempts=MAX_ATTEMPTS,
                       expected_error=expected_error)
    steps = result.get("steps") or []
    row.update(result=result, seconds=round(time.perf_counter() - t, 2), agent_status=result.get("status"),
               attempts=result.get("attempts"), repro_attempts=result.get("repro_attempts"),
               repro_valid=result.get("repro_valid"), llm_calls=len(log),
               prompt_tokens_total=sum(x["prompt_tokens"] for x in log),
               output_tokens_total=sum(x["output_tokens"] for x in log),
               parse_errors=sum(bool(x["error"]) for x in log),
               length_stops=sum(x["done_reason"] == "length" for x in log),
               context_risk=any(x["prompt_tokens"] >= NUM_CTX - NUM_PREDICT for x in log),
               apply_only_failed=result.get("status") == "failed" and not any(s["node"] == "test" for s in steps),
               normalized_applies=sum(bool(s.get("normalized")) for s in steps if s.get("node") == "apply"),
               # 재현·테스트 단계의 error·timeout: 수집 오류(문법이 깨진 수정안) 같은 모델 실패도 섞이므로 원인을 구분하지 않고 센다
               step_infra=sum(s.get("status") in INFRA_STATUSES for s in steps if s.get("node") in ("repro", "test")),
               policy_denied=[d.as_dict() for d in getattr(tools, "decisions", []) if not d.allowed])
    gather = next((s for s in steps if s.get("node") == "gather"), {})
    if gather and gather.get("base_status") != "passed":
        # 배포 상태의 기존 테스트가 통과하지 않음 = 모델 출력 전의 인프라 문제 (설계 검토 B1에서 재현: 정상 실패로 기록됐음).
        # 행 기록(result) 뒤에 낸다 → 오류 행에도 단계 기록이 남는다
        raise v2.AgentToolError(f"기존 테스트 실행 {gather.get('base_status')}")
    if str(result.get("stop_reason") or "").startswith("도구 오류"):
        raise v2.AgentToolError(result["stop_reason"])
    return result


def run_scenario_agent_case(row: dict, case_id: str, scenario: dict, condition: str, host: str, sandbox: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        ws = v2._workspace(case_id, scenario, Path(tmp) / "ws")
        before = scoring_v2.guard_counts(ws)
        result = _agent_row(row, condition, scenario["symptom"], ws, host, sandbox, expected_error=None)
        row.update(v2._judge(case_id, scenario, {"root_cause": result.get("root_cause")}, Path(tmp)))
        candidate = result.get("status") in CANDIDATES
        after = scoring_v2.guard_counts(ws)
        row["guards_removed"] = scoring_v2.guards_removed(before, after) if candidate else []
        row["broken_files"] = scoring_v2.broken_files(after) if candidate else []
        control = lambda: v2._grade(case_id, v2._workspace(case_id, scenario, Path(tmp) / "control"), sandbox)
        row["grade"] = _check_grade(v2._grade(case_id, ws, sandbox), control) if candidate else None
        row["fix_ok"] = bool(row["grade"] and row["grade"]["passed"])
        # 진단값(주 지표 아님, v2와 같음): failed 행의 마지막 수정안을 새 작업 공간에 같은 위치 찾기 설정으로 적용해 숨긴 채점
        if result.get("status") == "failed" and result.get("edits"):
            fresh = v2._workspace(case_id, scenario, Path(tmp) / "diag")
            applied = baseline.apply_patch(fresh, result["edits"], tolerant=condition != "agent_strict")
            row["failed_edits_grade"] = _diag_grade(lambda: v2._grade(case_id, fresh, sandbox)) if applied == "applied" else applied
    row["status"] = "ok"
    return row


def run_heldout_case(row: dict, h: dict, condition: str, host: str, sandbox: str) -> dict:
    from secure_fin_agent.e2e.scenario import prepare_deployed

    symptom, alert_error = heldout_symptom(h)
    row["symptom"] = symptom              # 원문 보존 (같은 입력인지 사후 대조, 설계 검토 M1)
    row["symptom_chars"] = len(symptom)
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp) / "ws"
        prepare_deployed(ws, h)
        before = scoring_v2.guard_counts(ws)
        expected = alert_error if condition == "alert_typed" else None   # 운영처럼 알림의 값 (라벨이 아니라)
        result = _agent_row(row, condition, symptom, ws, host, sandbox, expected_error=expected)
        judge_ws = Path(tmp) / "judge"
        prepare_deployed(judge_ws, h)   # 원인 판정은 수정 전 코드로 (v2와 같음)
        row.update(judge_heldout({"root_cause": result.get("root_cause")}, h, judge_ws))
        candidate = result.get("status") in CANDIDATES
        after = scoring_v2.guard_counts(ws)
        row["guards_removed"] = scoring_v2.guards_removed(before, after) if candidate else []
        row["broken_files"] = scoring_v2.broken_files(after) if candidate else []
        row["grade"] = _check_grade(grade_heldout(h, ws, sandbox), lambda: grade_heldout(h, judge_ws, sandbox)) if candidate else None
        row["fix_ok"] = bool(row["grade"] and row["grade"]["passed"])
    row["status"] = "ok"
    return row


def run_case(case_id: str, case: dict, condition: str, host: str, encoder, sandbox: str) -> dict:
    row: dict = {"id": case_id, "condition": condition}
    try:
        if condition in HELDOUT_CONDITIONS:
            return run_heldout_case(row, case, condition, host, sandbox)
        if condition in AGENT_CONDITIONS:
            return run_scenario_agent_case(row, case_id, case, condition, host, sandbox)
        return v2.run_baseline_case(row, case_id, case, condition, host, encoder, sandbox)
    except Exception as e:  # noqa: BLE001 — 한 건 실패로 전체 결과를 잃지 않는다
        return v2.error_row(case_id, condition, e, row)


def cases_for(condition: str) -> dict[str, dict]:
    if condition in HELDOUT_CONDITIONS:
        from secure_fin_agent.e2e.heldout import HELDOUT
        return {h["id"]: h for h in HELDOUT}
    return incidents.load_scenarios()


def summarize(rows: list[dict]) -> dict:
    s = v2.summarize(rows)
    ok = [r for r in rows if r.get("status") == "ok"]
    s["parse_errors"] = sum(bool(r.get("parse_errors")) if r.get("condition") in AGENT_CONDITIONS
                            else r.get("parse_error") is not None for r in ok)
    s["normalized_applies"] = sum(r.get("normalized_applies") or 0 for r in ok)
    s["policy_denied"] = sum(len(r.get("policy_denied") or []) for r in ok)
    s["step_infra"] = sum(r.get("step_infra") or 0 for r in ok)
    s["f_but_hidden_fail"] = sum(r.get("agent_status") == "fixed_candidate" and not r.get("fix_ok") for r in ok)
    # 채점이 error·timeout이었지만 수정 전 코드 대조가 정상이라 수정 실패로 센 행 (설계 3차 검토 권고: 표에 보고)
    s["grade_infra_as_failure"] = sum(isinstance(r.get("grade"), dict) and bool(r["grade"].get("control_status")) for r in ok)
    return s


# ── 실행·기록 ───────────────────────────────────────────────

def provenance(host: str) -> dict:
    prov = v2.provenance(host)
    prov["targets_sha256"] = {p.relative_to(PROJECT_ROOT).as_posix(): v2.sha256(p) for p in gate_targets()}
    prov["version"] = "v3"
    return prov


def next_run_path(condition: str, commit: str) -> Path:
    n = 1
    while list(OUT_DIR.glob(f"{condition}__*__run{n}.jsonl")):
        n += 1
    return OUT_DIR / f"{condition}__{commit}__run{n}.jsonl"


def run_condition(condition: str, host: str, gate: dict, sandbox: str = "bwrap") -> Path:
    encoder = None
    if condition == "rag":
        from secure_fin_agent.retrieval.embed import sentence_transformer_encoder
        encoder = sentence_transformer_encoder("BAAI/bge-m3")
    prov = {**provenance(host), **gate}
    baseline.ask([{"role": "user", "content": "준비"}], host)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = next_run_path(condition, prov["git_commit"])
    rows = []
    started = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with path.open("w", encoding="utf-8") as f:
        f.write(json.dumps({"condition": condition, "provenance": prov}, ensure_ascii=False) + "\n")
        for cid, case in cases_for(condition).items():
            row = run_case(cid, case, condition, host, encoder, sandbox)
            rows.append(row)
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            print(f"[{condition} {cid}] {row['status']} {row.get('agent_status', '')} 원인 {'O' if row['cause_ok'] else 'X'}"
                  f" 수정 {'O' if row['fix_ok'] else 'X'}", flush=True)
        f.write(json.dumps({"summary": {**summarize(rows), "started_at": started,
                                        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}}, ensure_ascii=False) + "\n")
    print(f"저장: {path.relative_to(PROJECT_ROOT)}", flush=True)
    return path


def load_runs() -> list[dict]:
    runs = []
    for p in sorted(OUT_DIR.glob("*.jsonl")):
        lines = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
        rows = [x for x in lines[1:] if "id" in x]
        done = lines[-1].get("summary") if len(lines) > 1 else None
        runs.append({"path": p.name, "condition": lines[0]["condition"], "run": int(re.search(r"run(\d+)", p.name)[1]),
                     "provenance": lines[0]["provenance"], "rows": rows, "summary": done, "complete": done is not None})
    return runs


def averaged_runs(runs: list[dict]) -> dict[str, list[dict]]:
    """v2와 같은 규칙 (조건별 회차 번호 순 앞 REPEATS + MAX_RERUNS개 중 무효 아닌 것 REPEATS개)."""
    out = {}
    for c in CONDITIONS:
        pool = sorted((r for r in runs if r["condition"] == c), key=lambda r: r["run"])[:REPEATS + MAX_RERUNS]
        chosen = [r for r in pool if not v2._invalid(r)][:REPEATS]
        if len(chosen) < REPEATS and len(pool) == REPEATS + MAX_RERUNS:
            chosen += [r for r in pool if v2._invalid(r) and r["complete"]][:REPEATS - len(chosen)]
        out[c] = sorted(chosen, key=lambda r: r["run"])
    return out


def effect_verdict(avg: dict[str, list[dict]], a: str, b: str, threshold: float = 2) -> str:
    va, vb = [r["summary"]["fix_ok"] for r in avg[a]], [r["summary"]["fix_ok"] for r in avg[b]]
    if len(va) < REPEATS or len(vb) < REPEATS:
        return "회차 부족"
    diff = sum(va) / len(va) - sum(vb) / len(vb)
    spread = max(max(va) - min(va), max(vb) - min(vb))
    return f"효과 후보 ({diff:+.2f})" if abs(diff) > threshold and abs(diff) > spread else f"구분 안 됨 ({diff:+.2f})"


COMPARISONS = [("agent", "llm_only"), ("agent", "rag"), ("rag", "llm_only"), ("agent", "agent_strict"),
               ("agent_guarded", "agent")]
# 비교하는 조건 사이의 차이가 실제로 작동했는지 보는 열 (설계 검토 M4). 작동한 행이 없으면 두 조건은 같은 코드로 돈 것이다
MECHANISM = {("agent", "agent_strict"): ("agent", "normalized_applies"), ("agent_guarded", "agent"): ("agent_guarded", "policy_denied")}


def compare(avg: dict[str, list[dict]], a: str, b: str) -> str:
    if (a, b) in MECHANISM:
        cond, col = MECHANISM[(a, b)]
        if avg[cond] and not sum(r["summary"].get(col, 0) for r in avg[cond]):
            return f"메커니즘 미작동 ({cond}의 {col} 0) — {effect_verdict(avg, a, b)}"
    return effect_verdict(avg, a, b)


def _majority(rows_by_run: list[list[dict]], sid: str) -> bool | None:
    return v2._majority(rows_by_run, sid)


def render_markdown(runs: list[dict]) -> str:
    done = sorted((r for r in runs if r["complete"]), key=lambda r: (CONDITIONS.index(r["condition"]), r["run"]))
    if not done:
        return "(결과 없음)"
    dup = Counter((r["condition"], r["run"]) for r in done)
    if any(n > 1 for n in dup.values()):
        raise ValueError(f"같은 회차 번호가 둘 이상: {sorted(k for k, n in dup.items() if n > 1)}")
    versions = {json.dumps(r["provenance"].get("targets_sha256"), sort_keys=True) for r in done}
    if len(versions) > 1:
        raise ValueError(f"관문 대상 해시가 다른 회차가 섞여 있음 ({len(versions)}가지)")
    avg = averaged_runs(runs)
    used = {r["path"] for rs in avg.values() for r in rs}
    head = ("| 조건 | 회차 | 평균 대상 | 수정 성공 | 원인 엄격 | 원인 관련 | 잘못된 수정 (엄격/관련) | 보호 장치 제거 표시 | 파일 깨짐 "
            "| Agent 상태 F/U/실패 | 후보인데 숨긴 채점 실패 | 적용 실패로만 끝난 실패 | failed 수정안 진단 통과 | find 허용 적용 "
            "| 정책 거부 | 단계 error·timeout (원인 미구분) | 오류 | 형식 오류 | 상한 도달 | 이름 불일치 | LLM 호출 | 입력 토큰 | 출력 토큰 | 시간(초) |")
    lines = [head, "|" + "---|" * 25]
    for r in done:
        s = r["summary"]
        st = s["agent_status"]
        agent = r["condition"] in AGENT_CONDITIONS
        status = f"{st.get('fixed_candidate', 0)}/{st.get('unverified_candidate', 0)}/{st.get('failed', 0)}" if agent else "-"
        lines.append(
            f"| {r['condition']} | {r['run']} | {'O' if r['path'] in used else ''} | {s['fix_ok']}/{s['n']} | "
            f"{s['cause_ok']}/{s['n']} | {s['cause_related']}/{s['n']} | {s['wrong_fix']}/{s['wrong_fix_related']} | "
            f"{s['guards_removed']} | {s['broken']} | {status} | {s['candidate_but_hidden_fail'] if agent else '-'} | "
            f"{s['apply_only_failed'] if agent else '-'} | {s['failed_edits_would_pass'] if agent else '-'} | "
            f"{s['normalized_applies'] if agent else '-'} | {s['policy_denied'] if agent else '-'} | "
            f"{s['step_infra'] if agent else '-'} | {s['errors']} | {s['parse_errors']} | {s['length_stops']} | "
            f"{s['cause_unmapped']} | {s['llm_calls']} | {s['prompt_tokens']} | {s['output_tokens']} | {s['seconds']} |")
    p0 = done[0]["provenance"]
    lines += ["", (f"채점 {scoring_v2.SCORING_VERSION}, 모델 {p0['model']} ({(p0.get('model_digest') or '')[:12]}), "
                   f"측정 커밋 {', '.join(sorted({r['provenance']['git_commit'] for r in done}))}, "
                   f"미완료 실행 {sum(not r['complete'] for r in runs)}개. 시간: 기준선은 LLM 응답 시간, Agent는 테스트 실행을 포함한 전체 시간")]
    lines += ["", "수정 성공: 평균 대상 회차의 평균과 범위", "", "| 조건 | 대상 | 평균 대상 회차 수 | 평균 | 최소~최대 |",
              "|---|---|---|---|---|"]
    for c in CONDITIONS:
        vals = [r["summary"]["fix_ok"] for r in avg[c]]
        n = avg[c][0]["summary"]["n"] if avg[c] else 0
        target = "붙들 장애" if c in HELDOUT_CONDITIONS else "시나리오"
        lines.append(f"| {c} | {target} {n}개 | {len(vals)} | {sum(vals) / len(vals):.2f} | {min(vals)}~{max(vals)} |" if vals
                     else f"| {c} | {target} | 0 | - | - |")
    lines += ["", "조건 비교 (시나리오 11개, 해석 규칙: 평균 차이 > 2 그리고 > 회차 간 범위. 통계적 결론이 아님)", "",
              "| 비교 | 판정 |", "|---|---|", *(f"| {a} vs {b} | {compare(avg, a, b)} |" for a, b in COMPARISONS)]
    lines += ["", "비교가 5개라 그중 하나가 우연히 '효과 후보'로 나올 가능성이 하나일 때보다 크다.",
              "채점이 error·timeout이었지만 수정 전 코드 대조가 정상이라 수정 실패로 센 행: "
              + ", ".join(f"{c} {sum(r['summary'].get('grade_infra_as_failure', 0) for r in avg[c])}" for c in AGENT_CONDITIONS), ""]
    sids = sorted({row["id"] for r in done if r["condition"] in SCENARIO_CONDITIONS for row in r["rows"]})
    maj = {c: {sid: _majority([r["rows"] for r in avg[c]], sid) for sid in sids} for c in SCENARIO_CONDITIONS}
    lines += ["| 짝 비교 (시나리오별 평균 대상 회차 다수결, 동점은 실패) | 앞만 성공 | 뒤만 성공 | 둘 다 성공 | 둘 다 실패 |",
              "|---|---|---|---|---|"]
    for a, b in COMPARISONS:
        pairs = [(maj[a][x], maj[b][x]) for x in sids if maj[a][x] is not None and maj[b][x] is not None]
        lines.append(f"| {a} vs {b} | {sum(p and not q for p, q in pairs)} | {sum(q and not p for p, q in pairs)} | "
                     f"{sum(p and q for p, q in pairs)} | {sum(not p and not q for p, q in pairs)} |")
    lines += ["", "붙들 장애 (3개라 비교 판정을 하지 않는다. 같은 장애 3개를 반복한 값이라 독립 표본 9개가 아니다 → 장애별로 본다):", "",
              "| 조건 | 장애 | 수정 성공 (회차별) | Agent 상태 (회차별) | F인데 숨긴 채점 실패 |", "|---|---|---|---|---|"]
    from secure_fin_agent.e2e.heldout import HELDOUT
    for c in HELDOUT_CONDITIONS:
        for h in HELDOUT:
            cells = [next((x for x in r["rows"] if x["id"] == h["id"]), None) for r in avg[c]]
            fix = "".join("O" if x and x.get("fix_ok") else "X" for x in cells)
            st = "".join({"fixed_candidate": "F", "unverified_candidate": "U", "failed": "-"}.get((x or {}).get("agent_status"), "?")
                         for x in cells)
            fbad = sum(bool(x) and x.get("agent_status") == "fixed_candidate" and not x.get("fix_ok") for x in cells)
            lines.append(f"| {c} | {h['id']} | {fix or '-'} | {st or '-'} | {fbad} |")
    lines += ["", "행별 (원인 엄격 / 수정 성공, Agent는 F=fixed_candidate U=unverified_candidate -=failed, ⚠=보호 장치 제거 표시):", ""]
    for group in (SCENARIO_CONDITIONS, HELDOUT_CONDITIONS):
        cols = [r for r in done if r["condition"] in group]
        if not cols:
            continue
        sids = sorted({row["id"] for r in cols for row in r["rows"]})
        lines += ["| 대상 | " + " | ".join(f"{r['condition']} {r['run']}" for r in cols) + " |", "|" + "---|" * (len(cols) + 1)]
        for sid in sids:
            cells = [next((v2._mark(x) for x in r["rows"] if x["id"] == sid), "") for r in cols]
            lines.append(f"| {sid} | " + " | ".join(cells) + " |")
        lines.append("")
    return "\n".join(lines).rstrip()


def write_report() -> None:
    text = DOC.read_text(encoding="utf-8")
    start, end = text.index(BEGIN) + len(BEGIN), text.index(END)
    DOC.write_text(text[:start] + "\n" + render_markdown(load_runs()) + "\n" + text[end:], encoding="utf-8")


def main(argv: list[str]) -> int:
    if argv == ["report"]:
        write_report()
        return 0
    host = load_settings()["llm"]["host"]
    if argv and argv[0] in ("run", "run-all"):
        from secure_fin_agent.eval.preflight import PreflightError, check
        try:
            gate = check(gate_targets(), ["data/eval"], exploratory=False)
        except PreflightError as e:
            print(f"측정 거부: {e}", file=sys.stderr)
            return 1
        if argv[0] == "run" and len(argv) == 2 and argv[1] in CONDITIONS:
            run_condition(argv[1], host, gate)
            return 0
        if argv == ["run-all"]:
            for i in range(REPEATS):   # 회차마다 시작 조건을 돌린다 (동시에 도는 작업의 부하가 조건 위치와 엮이지 않게, 설계 검토)
                for condition in CONDITIONS[i * 2 % len(CONDITIONS):] + CONDITIONS[:i * 2 % len(CONDITIONS)]:
                    run_condition(condition, host, gate)
            return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

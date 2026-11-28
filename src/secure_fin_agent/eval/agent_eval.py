"""[서버] Day 11 Agent 평가: Agent와 기준선(B0 llm_only, B1 rag)을 채점 규칙 v2로 같은 표에 놓는다.

    python -m secure_fin_agent.eval.agent_eval pilot <조건>   # 형식 확인 (시험용 버그 PILOT, 결과는 exploratory/)
    python -m secure_fin_agent.eval.agent_eval run <조건>     # 시나리오 11개 1회 (관문 통과 필요)
    python -m secure_fin_agent.eval.agent_eval run-all       # 조건 3개 × REPEATS회, 회차마다 조건을 번갈아
    python -m secure_fin_agent.eval.agent_eval report        # docs/agent-eval.md 표 생성

조건 (측정 전에 고정)
- agent: Day 10 그래프 그대로 (수정안 시도 3회, 재현 시도 2회, 벡터 검색, 테스트는 bwrap).
- llm_only / rag: Day 7 기준선과 같은 프롬프트(b3)·호출로 다시 측정하고 v2로 채점한다 (v1 결과 3/11은 docs/baseline.md에 그대로 둔다).
세 조건 모두 같은 모델·옵션(qwen3.5:9b, temperature 0, seed 0, num_ctx 32768, 추론 끔)이다. 예산은 다르다:
기준선은 LLM 1회, Agent는 3~6회 + 테스트 실행. 그래서 행마다 LLM 호출 수·토큰·시간을 남기고 표에 적는다.

행 하나 = 시나리오 하나의 한 회차. 끝나는 대로 파일에 쓴다 (중간에 죽어도 앞 행이 남는다). 예외가 나면 오류 행으로 남기고
그때까지 받은 LLM 답은 보존한다 (채점 v2). 오류 행이 있는 회차는 평균에서 빼고 다시 돌린다 (docs/agent-eval-design.md).
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from secure_fin_agent.config import PROJECT_ROOT, load_settings
from secure_fin_agent.eval import baseline, incidents, scoring_v2
from secure_fin_agent.eval.preflight import sha256

CONDITIONS = ("llm_only", "rag", "agent")
REPEATS = 3
MAX_RERUNS = 2      # 오류 회차를 다시 돌리는 상한 (조건별). 계속 다시 돌려 고르는 효과를 막는다
MAX_ATTEMPTS = 3
OUT_DIR = PROJECT_ROOT / "data" / "eval" / "agent_v2"
DOC = PROJECT_ROOT / "docs" / "agent-eval.md"
BEGIN, END = "<!-- 결과표 시작: agent_eval report 가 생성, 손으로 고치지 말 것 -->", "<!-- 결과표 끝 -->"
CANDIDATES = ("fixed_candidate", "unverified_candidate")


DESIGN_DOC = PROJECT_ROOT / "docs" / "agent-eval-design.md"   # 측정 방법·해석 규칙 (관문 대상: 결과를 본 뒤 못 바꾸게)


def gate_targets() -> list[Path]:
    """결과를 정하는 모든 파일: 기준선 대상 + 채점 v2 + Agent 코드 + 설계 문서 + 의존성 잠금 파일 (설계 검토 M3)."""
    src = PROJECT_ROOT / "src" / "secure_fin_agent"
    return [*baseline.gate_targets(), Path(__file__), Path(scoring_v2.__file__), DESIGN_DOC, PROJECT_ROOT / "uv.lock",
            src / "agent" / "graph.py", src / "agent" / "tools.py", src / "agent" / "llm.py", src / "agent" / "run.py",
            src / "agent" / "pilot.py", src / "mcp_server" / "workspace.py", src / "schema.py",
            src / "ingest" / "legal_parser.py"]


def _workspace(case_id: str, scenario: dict, dest: Path) -> Path:
    if case_id == "pilot":
        from secure_fin_agent.agent.pilot import prepare_pilot
        return prepare_pilot(dest)
    return incidents.prepare(case_id, dest)


def _grade(case_id: str, ws: Path, sandbox: str) -> dict:
    if case_id == "pilot":
        from secure_fin_agent.agent.pilot import grade_pilot
        return grade_pilot(ws, sandbox_backend=sandbox, allow_unsandboxed=sandbox == "none")
    return scoring_v2.grade(case_id, ws, sandbox)


def _judge(case_id: str, scenario: dict, pred: dict | None, tmp: Path) -> dict:
    """원인 판정은 수정 전 작업 공간으로 한다 (수정안이 청크 경계를 바꿔도 판정이 흔들리지 않게)."""
    return scoring_v2.judge_cause(pred, scenario, _workspace(case_id, scenario, tmp / "judge"))


def run_baseline_case(row: dict, case_id: str, scenario: dict, mode: str, host: str, encoder, sandbox: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(case_id, scenario, Path(tmp) / "ws")
        before = scoring_v2.guard_counts(ws)
        knowledge = baseline.knowledge_for(scenario["symptom"], encoder) if mode == "rag" else None
        row["knowledge_ids"] = [k["id"] for k in knowledge] if knowledge else None
        answer = baseline.ask(baseline.build_messages(scenario["symptom"], baseline.code_context(ws), knowledge), host)
        row.update(answer, llm_calls=1, prompt_tokens_total=answer["prompt_tokens"] or 0,
                   output_tokens_total=answer["output_tokens"] or 0, seconds=answer["latency_s"])  # 예외가 나도 답은 남는다
        pred = answer["parsed"]
        row.update(_judge(case_id, scenario, pred, Path(tmp)))
        row["patch"] = baseline.apply_patch(ws, pred.get("edits") or []) if pred else "parse_error"
        submitted = row["patch"] == "applied"     # 보호 장치 표시는 '제출된 패치'만 (Agent는 후보만): 분모를 맞춘다
        after = scoring_v2.guard_counts(ws)
        row["guards_removed"] = scoring_v2.guards_removed(before, after) if submitted else []
        row["broken_files"] = scoring_v2.broken_files(after) if submitted else []
        row["grade"] = _grade(case_id, ws, sandbox) if submitted else None
    row.update(status="ok", fix_ok=bool(row["grade"] and row["grade"]["passed"]))
    return row


class AgentToolError(RuntimeError):
    """Agent 안의 도구 오류(LLM 연결·샌드박스·재귀 상한 등). run_agent는 이를 failed로 돌려주지만 측정에서는 오류 행이다."""


def _recording(llm, log: list):
    """LLM 호출마다 원답을 남긴다 (그래프 코드를 바꾸지 않고 측정 후 원값으로 분석할 수 있게)."""
    def call(node, messages, schema):
        reply = llm(node, messages, schema)
        log.append({"node": node, "raw": (reply.raw or "")[:6000], "error": reply.error,
                    "done_reason": getattr(reply, "done_reason", None), "prompt_tokens": reply.prompt_tokens,
                    "output_tokens": reply.output_tokens, "latency_s": reply.latency_s})
        return reply
    return call


def run_agent_case(row: dict, case_id: str, scenario: dict, host: str, sandbox: str) -> dict:
    from secure_fin_agent.agent.graph import run_agent
    from secure_fin_agent.agent.llm import NUM_CTX, NUM_PREDICT, ollama
    from secure_fin_agent.agent.run import build_search
    from secure_fin_agent.agent.tools import AgentTools

    row["llm_log"] = log = []
    with tempfile.TemporaryDirectory() as tmp:
        ws = _workspace(case_id, scenario, Path(tmp) / "ws")
        before = scoring_v2.guard_counts(ws)
        index, row["index"] = build_search(ws, "vector")
        t = time.perf_counter()
        result = run_agent(scenario["symptom"], _recording(ollama(host), log),
                           AgentTools(ws, search=index, sandbox_backend=sandbox, allow_unsandboxed=sandbox == "none"),
                           max_attempts=MAX_ATTEMPTS)
        steps = result.get("steps") or []
        row.update(result=result, seconds=round(time.perf_counter() - t, 2), agent_status=result.get("status"),
                   attempts=result.get("attempts"), repro_attempts=result.get("repro_attempts"),
                   repro_valid=result.get("repro_valid"), llm_calls=len(log),
                   prompt_tokens_total=sum(x["prompt_tokens"] for x in log),
                   output_tokens_total=sum(x["output_tokens"] for x in log),
                   parse_errors=sum(bool(x["error"]) for x in log),
                   length_stops=sum(x["done_reason"] == "length" for x in log),
                   context_risk=any(x["prompt_tokens"] >= NUM_CTX - NUM_PREDICT for x in log),
                   apply_only_failed=result.get("status") == "failed" and not any(s["node"] == "test" for s in steps))
        if str(result.get("stop_reason") or "").startswith("도구 오류"):
            raise AgentToolError(result["stop_reason"])
        row.update(_judge(case_id, scenario, {"root_cause": result.get("root_cause")}, Path(tmp)))
        candidate = result.get("status") in CANDIDATES
        after = scoring_v2.guard_counts(ws)
        row["guards_removed"] = scoring_v2.guards_removed(before, after) if candidate else []
        row["broken_files"] = scoring_v2.broken_files(after) if candidate else []
        row["grade"] = _grade(case_id, ws, sandbox) if candidate else None
        row["fix_ok"] = bool(row["grade"] and row["grade"]["passed"])
        # 진단값(주 지표 아님): failed 행의 마지막 수정안을 새 작업 공간에 적용해 숨긴 채점. Agent 자기 테스트가 맞는 수정을 버렸는지 본다
        if result.get("status") == "failed" and result.get("edits") and case_id != "pilot":
            fresh = _workspace(case_id, scenario, Path(tmp) / "diag")
            applied = baseline.apply_patch(fresh, result["edits"])
            row["failed_edits_grade"] = _grade(case_id, fresh, sandbox) if applied == "applied" else applied
    row["status"] = "ok"
    return row


def error_row(case_id: str, condition: str, exc: Exception, partial: dict | None = None) -> dict:
    return {**(partial or {}), "id": case_id, "condition": condition, "status": "error",
            "error": f"{type(exc).__name__}: {str(exc)[:300]}", "cause_ok": False, "cause_related": False,
            "fix_ok": False, "guards_removed": (partial or {}).get("guards_removed", [])}


def run_case(case_id: str, scenario: dict, condition: str, host: str, encoder, sandbox: str) -> dict:
    row: dict = {"id": case_id, "condition": condition}   # 단계마다 채운다 → 예외가 나도 그때까지의 값(LLM 답 포함)이 남는다
    try:
        if condition == "agent":
            return run_agent_case(row, case_id, scenario, host, sandbox)
        return run_baseline_case(row, case_id, scenario, condition, host, encoder, sandbox)
    except Exception as e:  # noqa: BLE001 — 한 건 실패로 전체 결과를 잃지 않는다
        return error_row(case_id, condition, e, row)


def summarize(rows: list[dict]) -> dict:
    ok = [r for r in rows if r.get("status") == "ok"]
    agent_status = Counter(r.get("agent_status") for r in ok if r.get("agent_status"))
    cand = [r for r in ok if r.get("agent_status") in CANDIDATES]
    diag = [r.get("failed_edits_grade") for r in ok]
    return {"n": len(rows), "fix_ok": sum(bool(r.get("fix_ok")) for r in rows),
            "cause_ok": sum(bool(r.get("cause_ok")) for r in rows),
            "cause_related": sum(bool(r.get("cause_related")) for r in rows),
            "wrong_fix": sum(bool(r.get("fix_ok")) and not r.get("cause_ok") for r in rows),
            "wrong_fix_related": sum(bool(r.get("fix_ok")) and not r.get("cause_related") for r in rows),
            "guards_removed": sum(bool(r.get("guards_removed")) for r in rows),
            "broken": sum(bool(r.get("broken_files")) for r in rows),
            "errors": len(rows) - len(ok), "agent_status": dict(agent_status),
            "candidate_but_hidden_fail": sum(not r["fix_ok"] for r in cand),
            "apply_only_failed": sum(bool(r.get("apply_only_failed")) for r in ok),
            "failed_edits_would_pass": sum(isinstance(d, dict) and bool(d.get("passed")) for d in diag),
            "patch_applied": sum(r.get("patch") == "applied" for r in ok),
            "cause_unmapped": sum(bool(r.get("cause_unmapped")) for r in ok),
            "parse_errors": sum(bool(r.get("parse_errors")) if r.get("condition") == "agent"
                                else r.get("parse_error") is not None for r in ok),
            "length_stops": sum(bool(r.get("length_stops")) or r.get("done_reason") == "length" for r in ok),
            "context_risk": sum(bool(r.get("context_risk")) for r in ok),
            "llm_calls": sum(r.get("llm_calls") or 0 for r in rows),
            "prompt_tokens": sum(r.get("prompt_tokens_total") or 0 for r in rows),
            "output_tokens": sum(r.get("output_tokens_total") or 0 for r in rows),
            "seconds": round(sum(r.get("seconds") or 0 for r in rows), 1),
            "unsandboxed_grades": sum(isinstance(g, dict) and g.get("sandbox") not in (None, "bwrap")
                                      for r in rows if r.get("id") != "pilot"
                                      for g in (r.get("grade"), r.get("failed_edits_grade")))}


def provenance(host: str) -> dict:
    from importlib.metadata import version

    from secure_fin_agent.agent import llm as agent_llm

    prov = baseline.provenance(host)
    prov["git_commit_full"] = subprocess.run(["git", "rev-parse", "HEAD"], cwd=PROJECT_ROOT, capture_output=True,
                                             text=True, check=True).stdout.strip()
    prov["targets_sha256"] = {p.relative_to(PROJECT_ROOT).as_posix(): sha256(p) for p in gate_targets()}
    prov["versions"].update({p: version(p) for p in ("langgraph", "pytest")})
    prov.update(scoring=scoring_v2.SCORING_VERSION, max_attempts=MAX_ATTEMPTS, repeats_planned=REPEATS,
                agent_model=agent_llm.MODEL, agent_options=agent_llm.OPTIONS)
    return prov


def next_run_path(condition: str, commit: str) -> Path:
    """회차 번호는 조건별 전체 순번이다 (커밋이 바뀌어도 이어진다: 설계 재검토 N1). 기존 결과를 덮어쓰지 않는다."""
    n = 1
    while list(OUT_DIR.glob(f"{condition}__*__run{n}.jsonl")):
        n += 1
    return OUT_DIR / f"{condition}__{commit}__run{n}.jsonl"


def run_condition(condition: str, host: str, gate: dict, sandbox: str = "bwrap") -> Path:
    encoder = None
    if condition == "rag":
        from secure_fin_agent.retrieval.embed import sentence_transformer_encoder
        encoder = sentence_transformer_encoder("BAAI/bge-m3")
    prov = {**provenance(host), **gate}     # 결과보다 먼저 기록
    baseline.ask([{"role": "user", "content": "준비"}], host)  # 모델 적재 (측정에서 제외)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = next_run_path(condition, prov["git_commit"])
    rows = []
    with path.open("w", encoding="utf-8") as f:
        f.write(json.dumps({"condition": condition, "provenance": prov}, ensure_ascii=False) + "\n")
        for sid, sc in incidents.load_scenarios().items():
            row = run_case(sid, sc, condition, host, encoder, sandbox)
            rows.append(row)
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            print(f"[{condition} {sid}] {row['status']} {row.get('agent_status', '')} 원인 {'O' if row['cause_ok'] else 'X'}"
                  f" 수정 {'O' if row['fix_ok'] else 'X'}", flush=True)
        f.write(json.dumps({"summary": summarize(rows)}, ensure_ascii=False) + "\n")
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


def _mark(r: dict) -> str:
    if r.get("status") != "ok":
        return "오류"
    s = ("O" if r.get("cause_ok") else "X") + "/" + ("O" if r.get("fix_ok") else "X")
    if r.get("agent_status"):
        s += {"fixed_candidate": " F", "unverified_candidate": " U", "failed": " -"}.get(r["agent_status"], " ?")
    return s + (" ⚠" if r.get("guards_removed") else "")


def _invalid(r: dict) -> bool:
    """평균에서 빼고 다시 돌릴 회차: 중간에 끊김, 오류 행이 있음, 숨긴 채점이 bwrap이 아닌 행이 있음 (설계 재검토 n4)."""
    return not r["complete"] or bool(r["summary"]["errors"] or r["summary"].get("unsandboxed_grades"))


def averaged_runs(runs: list[dict]) -> dict[str, list[dict]]:
    """평균 대상 (측정 전에 정한 규칙). 조건마다 회차 번호 순으로 앞의 REPEATS + MAX_RERUNS개만 후보로 본다.
    그중 무효가 아닌 회차를 번호 순으로 REPEATS개. 모자라면(재실행 상한에 닿음) 후보 안의 무효 회차를 번호 순으로 채우고,
    그 회차의 오류 행은 실패로 센다. 후보 밖 회차는 평균에 넣지 않는다."""
    out = {}
    for c in CONDITIONS:
        # 끊긴 회차도 후보 자리를 차지한다 (결과를 보고 중단해 상한을 비켜 가지 못하게: 3차 검토)
        pool = sorted((r for r in runs if r["condition"] == c), key=lambda r: r["run"])[:REPEATS + MAX_RERUNS]
        chosen = [r for r in pool if not _invalid(r)][:REPEATS]
        if len(chosen) < REPEATS and len(pool) == REPEATS + MAX_RERUNS:
            chosen += [r for r in pool if _invalid(r) and r["complete"]][:REPEATS - len(chosen)]
        out[c] = sorted(chosen, key=lambda r: r["run"])
    return out


def effect_verdict(avg: dict[str, list[dict]], a: str, b: str) -> str:
    """해석 규칙을 계산으로: 평균 차이 > 2 그리고 두 조건 각각의 회차 간 범위보다 크면 '효과 후보', 아니면 '구분 안 됨'."""
    va, vb = [r["summary"]["fix_ok"] for r in avg[a]], [r["summary"]["fix_ok"] for r in avg[b]]
    if len(va) < REPEATS or len(vb) < REPEATS:
        return "회차 부족"
    diff = sum(va) / len(va) - sum(vb) / len(vb)
    spread = max(max(va) - min(va), max(vb) - min(vb))
    return f"효과 후보 ({diff:+.2f})" if abs(diff) > 2 and abs(diff) > spread else f"구분 안 됨 ({diff:+.2f})"


def _majority(rows_by_run: list[list[dict]], sid: str) -> bool | None:
    """회차 다수결. 동점(평균 대상이 짝수 회)이면 실패로 본다."""
    vals = [next((bool(x.get("fix_ok")) for x in rows if x["id"] == sid), None) for rows in rows_by_run]
    vals = [v for v in vals if v is not None]
    return sum(vals) * 2 > len(vals) if vals else None


def render_markdown(runs: list[dict]) -> str:
    done = sorted((r for r in runs if r["complete"]), key=lambda r: (CONDITIONS.index(r["condition"]), r["run"]))
    if not done:
        return "(결과 없음)"
    dup = Counter((r["condition"], r["run"]) for r in done)
    if any(n > 1 for n in dup.values()):    # 설계 재검토 N1: 같은 조건에 같은 회차 번호가 둘이면 거부
        raise ValueError(f"같은 회차 번호가 둘 이상: {sorted(k for k, n in dup.items() if n > 1)}")
    versions = {json.dumps(r["provenance"].get("targets_sha256"), sort_keys=True) for r in done}
    if len(versions) > 1:   # 설계 검토 M4: 다른 코드·정답으로 잰 회차를 한 표에 섞지 않는다
        raise ValueError(f"관문 대상 해시가 다른 회차가 섞여 있음 ({len(versions)}가지) → 옛 결과를 하위 폴더로 옮길 것")
    avg = averaged_runs(runs)
    used = {r["path"] for rs in avg.values() for r in rs}
    head = ("| 조건 | 회차 | 평균 대상 | 수정 성공 | 원인 엄격 | 원인 관련 | 잘못된 수정 (엄격/관련) | 보호 장치 제거 표시 | 파일 깨짐 "
            "| Agent 상태 F/U/실패 | 후보인데 숨긴 채점 실패 | 적용 실패로만 끝난 실패 | 오류 | 형식 오류 | 상한 도달 | 이름 불일치 "
            "| LLM 호출 | 입력 토큰 | 출력 토큰 | 시간(초) |")
    lines = [head, "|" + "---|" * 20]
    for r in done:
        s = r["summary"]
        st = s["agent_status"]
        agent = r["condition"] == "agent"
        status = f"{st.get('fixed_candidate', 0)}/{st.get('unverified_candidate', 0)}/{st.get('failed', 0)}" if agent else "-"
        lines.append(
            f"| {r['condition']} | {r['run']} | {'O' if r['path'] in used else ''} | {s['fix_ok']}/{s['n']} | "
            f"{s['cause_ok']}/{s['n']} | {s['cause_related']}/{s['n']} | {s['wrong_fix']}/{s['wrong_fix_related']} | "
            f"{s['guards_removed']} | {s['broken']} | {status} | {s['candidate_but_hidden_fail'] if agent else '-'} | "
            f"{s['apply_only_failed'] if agent else '-'} | {s['errors']} | {s['parse_errors']} | {s['length_stops']} | "
            f"{s['cause_unmapped']} | {s['llm_calls']} | {s['prompt_tokens']} | {s['output_tokens']} | {s['seconds']} |")
    p0 = done[0]["provenance"]
    lines += ["", (f"채점 {scoring_v2.SCORING_VERSION}, 모델 {p0['model']} ({(p0.get('model_digest') or '')[:12]}), "
                   f"측정 커밋 {', '.join(sorted({r['provenance']['git_commit'] for r in done}))}, "
                   f"미완료 실행 {sum(not r['complete'] for r in runs)}개. 시간: 기준선은 LLM 응답 시간, Agent는 테스트 실행을 포함한 전체 시간")]
    # 평균과 회차 간 범위 (해석 규칙: 차이가 2건 이하이거나 같은 조건 회차 간 범위 이하이면 효과로 보지 않는다)
    lines += ["", "수정 성공: 평균 대상 회차의 평균과 범위", "", "| 조건 | 평균 대상 회차 수 | 평균 | 최소~최대 |", "|---|---|---|---|"]
    for c in CONDITIONS:
        vals = [r["summary"]["fix_ok"] for r in avg[c]]
        lines.append(f"| {c} | {len(vals)} | {sum(vals) / len(vals):.2f} | {min(vals)}~{max(vals)} |" if vals
                     else f"| {c} | 0 | - | - |")
    # 시나리오별 짝 비교 (회차 다수결)
    sids = sorted({row["id"] for r in done for row in r["rows"]})
    maj = {c: {sid: _majority([r["rows"] for r in avg[c]], sid) for sid in sids} for c in CONDITIONS}
    lines += ["", "조건 비교 (11개라 통계적 결론이 아님. 짝 비교는 평균 대상 회차의 다수결, 동점은 실패)"]
    lines += ["", "| 비교 | 해석 규칙 판정 (평균 차이 > 2 그리고 > 회차 간 범위) |", "|---|---|",
              *(f"| agent vs {c} | {effect_verdict(avg, 'agent', c)} |" for c in ("llm_only", "rag")),
              f"| rag vs llm_only | {effect_verdict(avg, 'rag', 'llm_only')} |", ""]
    lines += ["| 비교 | Agent만 성공 | 기준선만 성공 | 둘 다 성공 | 둘 다 실패 |", "|---|---|---|---|---|"]
    for c in ("llm_only", "rag"):
        pairs = [(maj["agent"][s], maj[c][s]) for s in sids if maj["agent"][s] is not None and maj[c][s] is not None]
        lines.append(f"| agent vs {c} | {sum(a and not b for a, b in pairs)} | {sum(b and not a for a, b in pairs)} | "
                     f"{sum(a and b for a, b in pairs)} | {sum(not a and not b for a, b in pairs)} |")
    lines += ["", "시나리오별 (원인 엄격 / 수정 성공, Agent는 F=fixed_candidate U=unverified_candidate -=failed, ⚠=보호 장치 제거 표시):", ""]
    cols = [f"{r['condition']} {r['run']}" for r in done]
    lines += ["| 시나리오 | " + " | ".join(cols) + " |", "|" + "---|" * (len(cols) + 1)]
    for sid in sids:
        cells = [next((_mark(x) for x in r["rows"] if x["id"] == sid), "") for r in done]
        lines.append(f"| {sid} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def write_report() -> None:
    text = DOC.read_text(encoding="utf-8")
    start, end = text.index(BEGIN) + len(BEGIN), text.index(END)
    DOC.write_text(text[:start] + "\n" + render_markdown(load_runs()) + "\n" + text[end:], encoding="utf-8")


def main(argv: list[str]) -> int:
    if argv == ["report"]:
        write_report()
        return 0
    host = load_settings()["llm"]["host"]
    if len(argv) == 2 and argv[0] == "pilot" and argv[1] in CONDITIONS:
        encoder = None
        if argv[1] == "rag":
            from secure_fin_agent.retrieval.embed import sentence_transformer_encoder
            encoder = sentence_transformer_encoder("BAAI/bge-m3")
        row = run_case("pilot", baseline.PILOT, argv[1], host, encoder, "bwrap")
        out = OUT_DIR / "exploratory"
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"pilot-{argv[1]}-{time.strftime('%Y%m%d-%H%M%S')}.json"
        path.write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({k: row.get(k) for k in ("status", "error", "agent_status", "cause_ok", "fix_ok",
                                                   "guards_removed", "llm_calls", "seconds")}, ensure_ascii=False))
        print("기록:", path.relative_to(PROJECT_ROOT))
        return 0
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
            for _ in range(REPEATS):
                for condition in CONDITIONS:
                    run_condition(condition, host, gate)
            return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""Day 7 기준선: 툴·재시도 없이 LLM에 한 번 물어서 장애 원인과 수정안을 얻을 수 있나.

조건
- B0 llm_only: 증상 문구 + 버그가 심어진 fin_service 코드 전체 (테스트 코드는 주지 않음)
- B1 rag: B0 + 런북·과거 장애 보고서 검색 결과 (Day 5 결정대로 벡터 상위 5개 + BM25 상위 3개, 중복 제거)
  → B0과 B1의 차이 = 지식베이스 검색의 기여

채점 (정답은 결과보다 먼저 정해져 있다)
- 원인 정답(cause_ok): 모델이 답한 (파일, 함수)의 청크가 "버그 주입으로 텍스트가 바뀐 청크"(Day 5 정답 v2와 같은 규칙)에 들어 있는가.
  그 청크가 최상위 코드 묶음(<module>)이면, 답한 이름이 버그로 바뀐 줄에서 정의되는 이름이어야 한다 (gold_for 참고).
  없는 함수 이름이면 오답 (chunk_id_for가 KeyError)
- 수정 성공(fix_ok): 수정안(찾아 바꾸기)을 작업 공간 복사본에 적용하고, 원래 테스트 전체(숨긴 테스트 포함)가 통과하는가.
  찾을 문자열이 정확히 한 번 나오지 않거나, fin_service/ 밖 파일이면 적용 실패 = 수정 실패.
  모델이 만든 코드가 테스트로 실행되므로 채점은 bwrap 샌드박스에서만 한다 (GPU 서버)
- 표본: 시나리오 11개 × 1회. temperature 0, seed 0. 통계적 비교에는 부족하다 (경향 확인용)

형식 확인은 평가 시나리오가 아니라 아래 PILOT(별도의 시험용 버그)으로만 한다 (평가 문제로 프롬프트를 다듬지 않기 위해).

    python -m secure_fin_agent.eval.baseline pilot                 # 형식 확인 (결과는 exploratory/)
    python -m secure_fin_agent.eval.baseline run llm_only           # 측정 (관문: 커밋 + 설계 검토 기록)
    python -m secure_fin_agent.eval.baseline run rag
    python -m secure_fin_agent.eval.baseline report                 # docs/baseline.md 표 갱신
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from importlib.metadata import version
from pathlib import Path

import httpx

from secure_fin_agent.config import PROJECT_ROOT, load_settings
from secure_fin_agent.eval import incidents
from secure_fin_agent.eval.metrics import mean
from secure_fin_agent.ingest.code_chunker import chunk_id_for, chunk_package

PROMPT_VERSION = "b1"
MODEL = "qwen3.5:9b"
OPTIONS = {"temperature": 0, "seed": 0, "num_ctx": 32768}
THINK = False
OUT_DIR = PROJECT_ROOT / "data" / "eval" / "baseline"
DOC = PROJECT_ROOT / "docs" / "baseline.md"
BEGIN, END = "<!-- 결과표 시작: baseline report 가 생성, 손으로 고치지 말 것 -->", "<!-- 결과표 끝 -->"
KNOWLEDGE_SEMANTIC, KNOWLEDGE_KEYWORD = 5, 3

SYSTEM = """당신은 금융 서비스 fin-service의 장애 대응 엔지니어입니다.
장애 알림·민원 문구와 서비스 코드를 보고 원인이 되는 함수를 찾고, 최소한으로 고치는 수정안을 만드세요.

규칙
- root_cause.file 은 'fin_service/파일.py', root_cause.function 은 함수 이름 또는 '클래스.메서드'
  (함수 밖 최상위 코드가 원인이면 그 줄에서 정의되는 이름, 예: 상수 이름)
- edits 의 find 는 주어진 코드에서 **그대로 복사한** 문자열이어야 하고, 그 파일 안에서 정확히 한 번만 나와야 합니다
- 수정은 fin_service/ 아래 파일만 합니다. 테스트를 고치거나 기능을 지우는 방식으로 우회하지 않습니다
- JSON만 출력합니다"""

SCHEMA = {
    "type": "object",
    "properties": {
        "root_cause": {"type": "object", "properties": {"file": {"type": "string"}, "function": {"type": "string"}},
                       "required": ["file", "function"]},
        "explanation": {"type": "string"},
        "edits": {"type": "array", "items": {"type": "object", "properties": {
            "file": {"type": "string"}, "find": {"type": "string"}, "replace": {"type": "string"}},
            "required": ["file", "find", "replace"]}},
    },
    "required": ["root_cause", "explanation", "edits"],
}

# 형식 확인용 시험 버그 (평가 11개와 다른 위치·유형). 계좌 마스킹이 14자리 계좌를 놓친다
PILOT = {
    "id": "pilot",
    "symptom": "[개인정보 점검] 일부 알림 메시지에 14자리 계좌번호가 가려지지 않은 채 남아 있음. 10~13자리 계좌는 정상 마스킹.",
    "edits": [{"file": "fin_service/logging_utils.py", "find": "ACCOUNT_DIGITS = range(10, 15)",
               "replace": "ACCOUNT_DIGITS = range(10, 14)"}],
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def code_context(workspace: Path) -> str:
    parts = []
    for path in sorted((workspace / "fin_service").glob("*.py")):
        parts.append(f"### {path.relative_to(workspace).as_posix()}\n```python\n{path.read_text(encoding='utf-8')}\n```")
    return "\n\n".join(parts)


def build_messages(symptom: str, code: str, knowledge: list[dict] | None) -> list[dict]:
    user = f"## 장애 접수\n{symptom}\n\n## 서비스 코드\n{code}"
    if knowledge is not None:
        docs = "\n\n".join(f"### {d['title']}\n{d['text']}" for d in knowledge)
        user += f"\n\n## 사내 문서 검색 결과 (런북·과거 장애 보고서)\n{docs}"
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def ask(messages: list[dict], host: str, model: str = MODEL) -> dict:
    payload = {"model": model, "messages": messages, "stream": False, "format": SCHEMA, "options": OPTIONS,
               "think": THINK}
    start = time.perf_counter()
    r = httpx.post(f"{host}/api/chat", json=payload, timeout=900)
    r.raise_for_status()
    body = r.json()
    raw = body["message"]["content"]
    try:
        parsed, parse_error = json.loads(raw), None
    except json.JSONDecodeError as e:
        parsed, parse_error = None, str(e)
    return {"raw": raw, "parsed": parsed, "parse_error": parse_error, "latency_s": round(time.perf_counter() - start, 2),
            "prompt_tokens": body.get("prompt_eval_count"), "output_tokens": body.get("eval_count")}


def apply_patch(workspace: Path, edits: list[dict]) -> str:
    """수정안을 적용한다. 성공하면 "applied", 아니면 실패 사유. 하나라도 실패하면 아무것도 바꾸지 않는다."""
    if not edits:
        return "no_edits"
    root = (workspace / "fin_service").resolve()
    staged: dict[Path, str] = {}
    for i, e in enumerate(edits):
        rel = str(e.get("file", ""))
        path = (workspace / rel).resolve()
        if not rel.startswith("fin_service/") or not path.is_relative_to(root) or not path.is_file():
            return f"edit{i}: 허용되지 않거나 없는 파일 {rel!r}"
        text = staged.get(path, path.read_text(encoding="utf-8"))
        count = text.count(e.get("find", "")) if e.get("find") else 0
        if count != 1:
            return f"edit{i}: find 문자열이 {count}번 나옴 ({rel})"
        staged[path] = text.replace(e["find"], e.get("replace", ""))
    for path, text in staged.items():
        path.write_text(text, encoding="utf-8")
    return "applied"


_ASSIGNED = re.compile(r"^([A-Za-z_]\w*)\s*(?::[^=]*)?=")


def gold_for(scenario: dict) -> dict:
    """정답: 버그 주입으로 텍스트가 바뀐 청크 (retrieval_bench 정답 v2와 같은 규칙) + 바뀐 최상위 줄에서 정의되는 이름.

    <module> 청크는 파일의 최상위 코드 전체(상수·import 등)를 한 덩어리로 묶는다. 그래서 같은 파일의 **다른 상수**를
    원인으로 답해도 "같은 청크"가 되어 정답으로 처리될 수 있다 (PILOT에서 발견: 실제 원인 ACCOUNT_DIGITS 대신 ACCOUNT_RE를 고침).
    그래서 <module> 청크로 맞힌 경우에는 답한 이름이 바뀐 줄에서 정의되는 이름이어야 정답으로 본다.
    """
    clean = {c.chunk_id: c.text for c in chunk_package(incidents.SERVICE_ROOT)}
    names: set[str] = set()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "svc"
        shutil.copytree(incidents.SERVICE_ROOT, root, ignore=incidents.WORKSPACE_IGNORE)
        incidents.apply_edits(scenario, root)
        chunks = sorted(c.chunk_id for c in chunk_package(root) if clean.get(c.chunk_id) != c.text)
        # 수정 문자열이 아니라 실제 파일에서 바뀐 줄을 본다 (수정 문자열에는 들여쓰기가 빠져 있어 함수 안 줄도 최상위처럼 보임)
        for rel in {e["file"] for e in scenario["edits"]}:
            before = (incidents.SERVICE_ROOT / rel).read_text(encoding="utf-8").splitlines()
            after = (root / rel).read_text(encoding="utf-8").splitlines()
            for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before, after).get_opcodes():
                if tag != "equal":
                    for line in before[i1:i2] + after[j1:j2]:
                        if (m := _ASSIGNED.match(line)) and not line.startswith((" ", "\t")):
                            names.add(m.group(1))
    return {"chunks": chunks, "module_names": sorted(names)}


def changed_chunks(scenario: dict) -> list[str]:
    return gold_for(scenario)["chunks"]


def cause_chunk(pred: dict | None, workspace: Path) -> str | None:
    try:
        rc = pred["root_cause"]
        return chunk_id_for(str(rc["file"]).strip(), str(rc["function"]).strip(), chunk_package(workspace))
    except (KeyError, TypeError):
        return None


def cause_correct(pred: dict | None, predicted_chunk: str | None, gold: dict) -> bool:
    if predicted_chunk not in gold["chunks"]:
        return False
    if predicted_chunk.endswith("::<module>"):
        return str(pred["root_cause"]["function"]).strip() in gold["module_names"]
    return True


def knowledge_for(symptom: str, encoder) -> list[dict]:
    from secure_fin_agent.ingest.doc_chunker import chunk_markdown
    from secure_fin_agent.ingest.loaders import load_dir
    from secure_fin_agent.mcp_server.search import _Corpus

    kb = PROJECT_ROOT / "knowledge"
    corpus = _Corpus([c for d in load_dir(kb / "runbooks") + load_dir(kb / "incidents") for c in chunk_markdown(d)],
                     encoder, "BAAI/bge-m3")
    hits = corpus.semantic(symptom, KNOWLEDGE_SEMANTIC)
    seen = {h["id"] for h in hits}
    hits += [h for h in corpus.keyword(symptom, KNOWLEDGE_KEYWORD) if h["id"] not in seen]
    return hits


def run_case(case_id: str, scenario: dict, mode: str, host: str, encoder, sandbox: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        if case_id == "pilot":
            ws = Path(tmp) / "ws"
            shutil.copytree(incidents.SERVICE_ROOT, ws, ignore=incidents.WORKSPACE_IGNORE)
            incidents.apply_edits(scenario, ws)
        else:
            ws = incidents.prepare(case_id, Path(tmp) / "ws")
        knowledge = knowledge_for(scenario["symptom"], encoder) if mode == "rag" else None
        answer = ask(build_messages(scenario["symptom"], code_context(ws), knowledge), host)
        gold = gold_for(scenario)
        predicted = cause_chunk(answer["parsed"], ws)
        patch = apply_patch(ws, (answer["parsed"] or {}).get("edits") or []) if answer["parsed"] else "parse_error"
        graded = None
        if patch == "applied" and case_id != "pilot":
            graded = incidents.grade(case_id, ws, sandbox_backend=sandbox)
    return {"id": case_id, "gold": gold, "predicted_chunk": predicted,
            "cause_ok": cause_correct(answer["parsed"], predicted, gold),
            "patch": patch, "fix_ok": bool(graded and graded["passed"]), "grade": graded,
            "knowledge_ids": [k["id"] for k in knowledge] if knowledge else None, **answer}


def summarize(rows: list[dict]) -> dict:
    return {"n": len(rows), "cause_acc": round(mean([float(r["cause_ok"]) for r in rows]), 3),
            "fix_rate": round(mean([float(r["fix_ok"]) for r in rows]), 3),
            "patch_applied": sum(r["patch"] == "applied" for r in rows),
            "parse_errors": sum(r["parse_error"] is not None for r in rows),
            "avg_latency_s": round(mean([r["latency_s"] for r in rows]), 1)}


def provenance(host: str) -> dict:
    def git(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True).stdout.strip()

    tags = httpx.get(f"{host}/api/tags", timeout=30).json()
    digest = next((m["digest"] for m in tags.get("models", []) if m["name"] == MODEL), None)
    return {"git_commit": git("rev-parse", "--short", "HEAD"),
            "git_dirty": bool(git("status", "--porcelain", "--", ".", ":(exclude)data/eval")),
            "scenarios_sha256": _sha256(incidents.SCENARIOS_FILE), "prompt_version": PROMPT_VERSION,
            "model": MODEL, "model_digest": digest, "options": OPTIONS, "think": THINK,
            "ollama_version": httpx.get(f"{host}/api/version", timeout=30).json().get("version"),
            "versions": {p: version(p) for p in ("httpx", "sentence-transformers")}}


def gate_targets() -> list[Path]:
    kb = PROJECT_ROOT / "knowledge"
    return [incidents.SCENARIOS_FILE, Path(__file__), Path(incidents.__file__),
            *sorted((kb / "runbooks").glob("*.md")), *sorted((kb / "incidents").glob("*.md"))]


def render_markdown(results: list[dict]) -> str:
    lines = ["| 조건 | 모델 | 원인 정답 | 수정 성공 | 수정안 적용 | 형식 오류 | 평균 응답(초) | 측정 커밋 |",
             "|---|---|---|---|---|---|---|---|"]
    for r in sorted(results, key=lambda r: r["mode"]):
        s, p = r["summary"], r["provenance"]
        n = s["n"]
        lines.append(f"| {r['mode']} | {p['model']} | {round(s['cause_acc'] * n)}/{n} | {round(s['fix_rate'] * n)}/{n} "
                     f"| {s['patch_applied']}/{n} | {s['parse_errors']} | {s['avg_latency_s']} | {p['git_commit']} |")
    return "\n".join(lines)


def load_results() -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(OUT_DIR.glob("*.json"))]


def write_report() -> None:
    text = DOC.read_text(encoding="utf-8")
    start, end = text.index(BEGIN) + len(BEGIN), text.index(END)
    DOC.write_text(text[:start] + "\n" + render_markdown(load_results()) + "\n" + text[end:], encoding="utf-8")


def main(argv: list[str]) -> int:
    if argv == ["report"]:
        write_report()
        return 0
    host = load_settings()["llm"]["host"]
    sandbox = "bwrap"
    if argv == ["pilot"]:
        row = run_case("pilot", PILOT, "llm_only", host, None, sandbox)
        out = OUT_DIR / "exploratory"
        out.mkdir(parents=True, exist_ok=True)
        (out / "pilot.json").write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({k: row[k] for k in ("cause_ok", "predicted_chunk", "patch", "parse_error", "latency_s",
                                               "prompt_tokens", "output_tokens")}, ensure_ascii=False))
        return 0
    if len(argv) != 2 or argv[0] != "run" or argv[1] not in {"llm_only", "rag"}:
        print(__doc__)
        return 2
    mode = argv[1]
    from secure_fin_agent.eval.preflight import PreflightError, check

    try:
        gate = check(gate_targets(), ["data/eval"], exploratory=False)
    except PreflightError as e:
        print(f"측정 거부: {e}", file=sys.stderr)
        return 1
    encoder = None
    if mode == "rag":
        from secure_fin_agent.retrieval.embed import sentence_transformer_encoder

        encoder = sentence_transformer_encoder("BAAI/bge-m3")
    rows = []
    for sid, sc in incidents.load_scenarios().items():
        row = run_case(sid, sc, mode, host, encoder, sandbox)
        rows.append(row)
        print(f"[{sid}] 원인 {'O' if row['cause_ok'] else 'X'} ({row['predicted_chunk']}) | 수정안 {row['patch']} | "
              f"수정 성공 {'O' if row['fix_ok'] else 'X'} | {row['latency_s']}초", flush=True)
    result = {"mode": mode, "summary": summarize(rows), "rows": rows, "provenance": {**provenance(host), **gate}}
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / f"{mode}__{re.sub(r'[^A-Za-z0-9.]+', '_', MODEL)}.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

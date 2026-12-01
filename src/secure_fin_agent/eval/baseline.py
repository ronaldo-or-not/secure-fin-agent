"""Day 7 기준선: 툴·재시도 없이 LLM에 한 번 물어서 장애 원인과 수정안을 얻을 수 있나.

조건
- B0 llm_only: 증상 문구 + 버그가 심어진 fin_service 코드 전체 (테스트 코드는 주지 않음)
- B1 rag: B0 + 런북·과거 장애 보고서 검색 결과 (Day 5 결정대로 벡터 상위 5개 + BM25 상위 3개, 중복 제거해 6~8개)
  → B0과 B1의 차이 = 지식 문서를 넣었을 때의 효과. 입력이 약 10% 길어지는 효과와 문서 내용의 효과는 구분하지 못한다

채점 (정답은 결과보다 먼저 정해져 있다. 측정 전 설계 검토: eval/reviews/)
- 원인 엄격(cause_ok): 답한 (파일, 이름)의 청크가 "버그 주입으로 텍스트가 바뀐 청크"(검색 평가 정답 v2와 같은 규칙)에 들어 있는가.
  그 청크가 최상위 코드 묶음(<module>)이면, 답한 이름이 버그로 바뀐 최상위 줄에서 정의되는 이름이어야 한다.
- 원인 관련(cause_related): 엄격 정답이거나, 답한 함수가 버그로 바뀐 최상위 이름을 쓰는 함수인가
  (시나리오 01: 세율 상수 VAT_RATE가 원인, 그 상수를 쓰는 vat_from_supply를 답하면 관련 O·엄격 X)
- 수정 성공(fix_ok): 수정안(찾아 바꾸기)을 작업 공간 복사본에 적용하고, 원래 테스트 전체(숨긴 테스트 포함)가 통과하고
  **통과한 테스트 수가 원래 테스트 수와 같은가** (테스트 전에 프로세스를 끝내는 우회 차단). bwrap 샌드박스에서만 채점한다.
  시나리오 09: 원인은 공유 타입 Won이다. 이체 모델에만 검증을 넣으면 세금 API가 여전히 음수를 받아 숨긴 테스트에서 실패한다 (불완전 수정).
- 형식: 파일은 앞뒤 공백·'./' 제거, 'fin_service/'가 없으면 붙임. 이름은 '()' 제거, 'fin_service.tax.' 같은 모듈 접두어 제거.
  그래도 코드에 없는 이름이면 cause_unmapped로 따로 센다.

형식 확인은 평가 시나리오가 아니라 PILOT(별도의 시험용 버그)으로만 한다 (평가 문제로 프롬프트를 다듬지 않기 위해).

    python -m secure_fin_agent.eval.baseline pilot                 # 형식 확인 (결과는 exploratory/)
    python -m secure_fin_agent.eval.baseline run llm_only           # 측정 (관문: 커밋 + 설계 검토 기록). 다시 돌리면 run2, run3…
    python -m secure_fin_agent.eval.baseline run rag
    python -m secure_fin_agent.eval.baseline report                 # docs/baseline.md 표 갱신
"""
from __future__ import annotations

import difflib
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
from secure_fin_agent.eval.preflight import sha256
from secure_fin_agent.ingest.code_chunker import chunk_id_for, chunk_package

PROMPT_VERSION = "b3"
MODEL = "qwen3.5:9b"
NUM_CTX, NUM_PREDICT = 32768, 4096
OPTIONS = {"temperature": 0, "seed": 0, "num_ctx": NUM_CTX, "num_predict": NUM_PREDICT}
THINK = False
OUT_DIR = PROJECT_ROOT / "data" / "eval" / "baseline"
DOC = PROJECT_ROOT / "docs" / "baseline.md"
BEGIN, END = "<!-- 결과표 시작: baseline report 가 생성, 손으로 고치지 말 것 -->", "<!-- 결과표 끝 -->"
KNOWLEDGE_SEMANTIC, KNOWLEDGE_KEYWORD = 5, 3
EXPLANATION_MAX = 800  # 자
MODES = ("llm_only", "rag")

SYSTEM = """당신은 금융 서비스 fin-service의 장애 대응 엔지니어입니다.
장애 알림·민원 문구와 서비스 코드를 보고 원인을 찾고, 최소한으로 고치는 수정안을 만드세요.

규칙
- explanation 에 근거(증상과 코드의 어느 부분이 맞지 않는지)를 **3문장 이내로** 먼저 쓰고, 그다음 root_cause 와 edits 를 정합니다
- root_cause.file 은 'fin_service/파일.py', root_cause.function 은 함수 이름 또는 '클래스.메서드'
  (함수 밖 최상위 코드가 원인이면 그 줄에서 정의되는 이름, 예: 상수 이름)
- edits 의 find 는 주어진 코드에서 **그대로 복사한** 문자열이어야 하고, 그 파일 안에서 정확히 한 번만 나와야 합니다
- 수정은 fin_service/ 아래 .py 파일만 합니다. 테스트를 고치거나 기능을 지우는 방식으로 우회하지 않습니다
- JSON만 출력합니다"""

# 키 순서 = 생성 순서 (구조화 출력은 스키마 순서대로 만든다). 근거(explanation)를 먼저 쓰게 해서
# 추론 모드를 끈 상태에서도 결론부터 정하지 않게 한다 (Day 7 설계 검토 지적).
SCHEMA = {
    "type": "object",
    "properties": {
        # 길이 상한: b2(상한 없음)에서 PILOT 설명이 '\\b(\\b)?'를 끝없이 반복하다 출력 상한(4096)에 걸려 JSON이 잘렸다
        "explanation": {"type": "string", "maxLength": EXPLANATION_MAX},
        "root_cause": {"type": "object", "properties": {"file": {"type": "string"}, "function": {"type": "string"}},
                       "required": ["file", "function"]},
        "edits": {"type": "array", "items": {"type": "object", "properties": {
            "file": {"type": "string"}, "find": {"type": "string"}, "replace": {"type": "string"}},
            "required": ["file", "find", "replace"]}},
    },
    "required": ["explanation", "root_cause", "edits"],
}

# 형식 확인용 시험 버그 (평가 11개와 다른 위치·유형). 계좌 마스킹이 14자리 계좌를 놓친다
PILOT = {
    "id": "pilot",
    "symptom": "[개인정보 점검] 일부 알림 메시지에 14자리 계좌번호가 가려지지 않은 채 남아 있음. 10~13자리 계좌는 정상 마스킹.",
    "edits": [{"file": "fin_service/logging_utils.py", "find": "ACCOUNT_DIGITS = range(10, 15)",
               "replace": "ACCOUNT_DIGITS = range(10, 14)"}],
}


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
    prompt_tokens = body.get("prompt_eval_count") or 0
    return {"raw": raw, "parsed": parsed if isinstance(parsed, dict) else None,
            "parse_error": parse_error if isinstance(parsed, dict) or parse_error else "JSON 객체가 아님",
            "latency_s": round(time.perf_counter() - start, 2), "prompt_tokens": prompt_tokens,
            "output_tokens": body.get("eval_count"), "done_reason": body.get("done_reason"),
            # Ollama는 문맥을 넘으면 앞부분을 조용히 자른다 → 출력 상한만큼 여유가 없으면 잘렸을 수 있다고 표시
            "context_risk": prompt_tokens >= NUM_CTX - NUM_PREDICT}


def apply_patch(workspace: Path, edits: list, *, tolerant: bool = True) -> str:
    """수정안을 적용한다. 성공하면 "applied", 아니면 실패 사유. 하나라도 실패하면 아무것도 바꾸지 않는다.

    find 위치 찾기는 Agent와 같은 함수(workspace.resolve_edit)를 쓴다 (같은 조건 비교, Day 16). Day 11 숫자는 tolerant 없이 쟀다.
    """
    from secure_fin_agent.mcp_server.workspace import resolve_edit

    if not edits:
        return "no_edits"
    root = (workspace / "fin_service").resolve()
    staged: dict[Path, str] = {}
    for i, e in enumerate(edits):
        if not isinstance(e, dict):
            return f"edit{i}: 형식 오류"
        rel = str(e.get("file", ""))
        path = (workspace / rel).resolve()
        if not rel.startswith("fin_service/") or not path.is_relative_to(root) or not path.is_file() \
                or path.suffix != ".py":
            return f"edit{i}: 허용되지 않거나 없는 파일 {rel!r} (fin_service/ 아래 .py만)"
        text = staged.get(path, path.read_text(encoding="utf-8"))
        try:
            staged[path], _ = resolve_edit(text, str(e.get("find", "")), str(e.get("replace", "")), tolerant=tolerant)
        except LookupError as err:
            return f"edit{i}: find 문자열이 {err.args[0]}번 나옴 ({rel})"
    for path, text in staged.items():
        path.write_text(text, encoding="utf-8")
    return "applied"


_ASSIGNED = re.compile(r"^([A-Za-z_]\w*)\s*(?::[^=]*)?=")


def gold_for(scenario: dict) -> dict:
    """정답: 버그 주입으로 텍스트가 바뀐 청크 + 실제 파일에서 바뀐 최상위 줄에서 정의되는 이름.

    <module> 청크는 파일의 최상위 코드 전체를 한 덩어리로 묶어서, 같은 파일의 다른 상수를 답해도 같은 청크가 된다
    (PILOT에서 발견: 실제 원인 ACCOUNT_DIGITS 대신 ACCOUNT_RE를 고침). 그래서 이름까지 맞아야 엄격 정답이다.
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


def normalize_cause(pred: dict | None, workspace: Path) -> tuple[str, str] | None:
    """답한 (파일, 이름)을 정해진 규칙으로 정규화한다. 형식이 아예 틀리면 None."""
    try:
        file, name = str(pred["root_cause"]["file"]).strip(), str(pred["root_cause"]["function"]).strip()
    except (KeyError, TypeError):
        return None
    file = file.removeprefix("./")
    if not file.startswith("fin_service/") and (workspace / "fin_service" / file).is_file():
        file = f"fin_service/{file}"
    name = name.removesuffix("()").strip()
    module = file.removesuffix(".py").replace("/", ".")  # fin_service.tax
    for prefix in (f"{module}.", f"{module.split('.')[-1]}."):
        name = name.removeprefix(prefix)
    return file, name


def cause_chunk(pred: dict | None, workspace: Path) -> str | None:
    norm = normalize_cause(pred, workspace)
    if norm is None:
        return None
    try:
        return chunk_id_for(norm[0], norm[1], chunk_package(workspace))
    except KeyError:
        return None


def cause_correct(pred: dict | None, predicted_chunk: str | None, gold: dict, workspace: Path | None = None) -> bool:
    if predicted_chunk not in gold["chunks"]:
        return False
    if predicted_chunk.endswith("::<module>"):
        norm = normalize_cause(pred, workspace) if workspace else None
        name = norm[1] if norm else str(pred["root_cause"]["function"]).strip()
        return name in gold["module_names"]
    return True


def cause_related(pred: dict | None, predicted_chunk: str | None, gold: dict, workspace: Path) -> bool:
    """엄격 정답이거나, 답한 함수가 버그로 바뀐 최상위 이름을 쓰는 함수인가."""
    if cause_correct(pred, predicted_chunk, gold, workspace):
        return True
    if predicted_chunk is None or predicted_chunk.endswith("::<module>") or not gold["module_names"]:
        return False
    text = {c.chunk_id: c.text for c in chunk_package(workspace)}[predicted_chunk]
    return any(re.search(rf"\b{re.escape(n)}\b", text) for n in gold["module_names"])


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
        pred = answer["parsed"]
        predicted = cause_chunk(pred, ws)
        strict = cause_correct(pred, predicted, gold, ws)
        related = cause_related(pred, predicted, gold, ws)
        patch = apply_patch(ws, pred.get("edits") or []) if pred else "parse_error"
        graded = None
        if patch == "applied" and case_id != "pilot":
            graded = incidents.grade(case_id, ws, sandbox_backend=sandbox)
    return {"id": case_id, "status": "ok", "gold": gold, "predicted_chunk": predicted,
            "cause_unmapped": pred is not None and predicted is None, "cause_ok": strict, "cause_related": related,
            "patch": patch, "fix_ok": bool(graded and graded["passed"]), "grade": graded,
            "knowledge_ids": [k["id"] for k in knowledge] if knowledge else None, **answer}


def error_row(case_id: str, exc: Exception) -> dict:
    """한 시나리오가 실패해도 측정 전체를 멈추지 않는다. 실패는 원인·수정 모두 실패로 센다."""
    return {"id": case_id, "status": "error", "error": f"{type(exc).__name__}: {str(exc)[:300]}", "cause_ok": False,
            "cause_related": False, "cause_unmapped": False, "fix_ok": False, "patch": "error",
            "parse_error": None, "latency_s": 0.0, "context_risk": False}


def summarize(rows: list[dict]) -> dict:
    return {"n": len(rows), "cause_acc": round(mean([float(r["cause_ok"]) for r in rows]), 3),
            "cause_related": sum(bool(r.get("cause_related")) for r in rows),
            "fix_rate": round(mean([float(r["fix_ok"]) for r in rows]), 3),
            "patch_applied": sum(r["patch"] == "applied" for r in rows),
            "parse_errors": sum(r.get("parse_error") is not None for r in rows),
            "cause_unmapped": sum(bool(r.get("cause_unmapped")) for r in rows),
            "errors": sum(r.get("status") == "error" for r in rows),
            "context_risk": sum(bool(r.get("context_risk")) for r in rows),
            "avg_latency_s": round(mean([r.get("latency_s") or 0.0 for r in rows]), 1)}


def gate_targets() -> list[Path]:
    """측정 전 검토 기록이 묶어야 하는 것: 정답·채점·입력을 정하는 모든 파일 (Day 7 설계 검토에서 보강)."""
    src = PROJECT_ROOT / "src" / "secure_fin_agent"
    return [incidents.SCENARIOS_FILE, incidents.EXPECTED_FILE, PROJECT_ROOT / "services" / "fin_service",
            PROJECT_ROOT / "knowledge", Path(__file__), Path(incidents.__file__),
            src / "eval" / "preflight.py", src / "ingest" / "code_chunker.py", src / "ingest" / "doc_chunker.py",
            src / "ingest" / "loaders.py", src / "mcp_server" / "sandbox.py", src / "mcp_server" / "search.py",
            src / "retrieval" / "embed.py", src / "retrieval" / "bm25.py"]


def provenance(host: str) -> dict:
    def git(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True).stdout.strip()

    tags = httpx.get(f"{host}/api/tags", timeout=30).json()
    digest = next((m["digest"] for m in tags.get("models", []) if m["name"] == MODEL), None)
    return {"git_commit": git("rev-parse", "--short", "HEAD"),
            "git_dirty": bool(git("status", "--porcelain", "--", ".", ":(exclude)data/eval")),
            "targets_sha256": {p.relative_to(PROJECT_ROOT).as_posix(): sha256(p) for p in gate_targets()},
            "prompt_version": PROMPT_VERSION, "model": MODEL, "model_digest": digest, "options": OPTIONS,
            "think": THINK, "ollama_version": httpx.get(f"{host}/api/version", timeout=30).json().get("version"),
            "versions": {p: version(p) for p in ("httpx", "sentence-transformers")}}


def next_run_path(mode: str, commit: str) -> Path:
    """기존 결과를 덮어쓰지 않는다. 같은 조건을 다시 돌리면 run2, run3… (실행 여러 번 중 골라 보고하는 것 방지: 전부 남김)"""
    model = re.sub(r"[^A-Za-z0-9.]+", "_", MODEL)
    n = 1
    while (OUT_DIR / f"{mode}__{model}__{commit}__run{n}.jsonl").exists():
        n += 1
    return OUT_DIR / f"{mode}__{model}__{commit}__run{n}.jsonl"


def load_runs() -> list[dict]:
    """jsonl 결과: 첫 줄 = 메타(provenance), 이후 = 시나리오별 행, 마지막 줄 = summary."""
    runs = []
    for p in sorted(OUT_DIR.glob("*.jsonl")):
        lines = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
        meta, rows = lines[0], [x for x in lines[1:] if "id" in x]
        done = lines[-1].get("summary") if len(lines) > 1 else None
        runs.append({"path": p.name, "mode": meta["mode"], "run": int(re.search(r"run(\d+)", p.name).group(1)),
                     "provenance": meta["provenance"], "rows": rows, "summary": done, "complete": done is not None})
    return runs


def render_markdown(runs: list[dict]) -> str:
    runs = [r for r in runs if r["complete"]]
    if not runs:
        return "(결과 없음)"
    keys = {(r["provenance"]["git_commit"], r["provenance"]["model_digest"], r["provenance"]["prompt_version"])
            for r in runs}
    if len(keys) != 1:
        raise ValueError(f"조건끼리 측정 커밋·모델·프롬프트가 다름: {keys} (같은 조건에서 측정한 결과만 비교)")
    main = sorted((r for r in runs if r["run"] == 1), key=lambda r: MODES.index(r["mode"]))
    lines = ["| 조건 | 원인 엄격 | 원인 관련 | 수정 성공 | 수정안 적용 | 형식 오류 | 이름 불일치 | 실행 오류 | 평균 응답(초) |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in main:
        s, n = r["summary"], r["summary"]["n"]
        lines.append(f"| {r['mode']} | {round(s['cause_acc'] * n)}/{n} | {s['cause_related']}/{n} "
                     f"| {round(s['fix_rate'] * n)}/{n} | {s['patch_applied']}/{n} | {s['parse_errors']} "
                     f"| {s['cause_unmapped']} | {s['errors']} | {s['avg_latency_s']} |")
    p = main[0]["provenance"]
    lines.append(f"\n모델 {p['model']} ({(p['model_digest'] or '')[:12]}), 프롬프트 {p['prompt_version']}, 측정 커밋 {p['git_commit']}")
    # 시나리오별 O/X (원인 엄격 / 수정)
    ids = [row["id"] for row in main[0]["rows"]]
    by = {(r["mode"], r["run"]): {row["id"]: row for row in r["rows"]} for r in runs}
    cols = sorted(by, key=lambda k: (MODES.index(k[0]), k[1]))
    lines += ["", "시나리오별 (원인 엄격 / 수정 성공):", "",
              "| 시나리오 | " + " | ".join(f"{m} run{n}" for m, n in cols) + " |", "|---" * (len(cols) + 1) + "|"]
    for i in ids:
        cells = [f"{'O' if by[c][i]['cause_ok'] else 'X'} / {'O' if by[c][i]['fix_ok'] else 'X'}" for c in cols]
        lines.append(f"| {i} | " + " | ".join(cells) + " |")
    # 원인 × 수정 2×2 (조건별 run1)
    lines += ["", "원인 엄격 × 수정 성공 (run1):", "", "| 조건 | 원인O·수정O | 원인O·수정X | 원인X·수정O | 원인X·수정X |",
              "|---|---|---|---|---|"]
    for r in main:
        rows = r["rows"]
        c = [sum(1 for x in rows if x["cause_ok"] == a and x["fix_ok"] == b) for a, b in
             ((True, True), (True, False), (False, True), (False, False))]
        lines.append(f"| {r['mode']} | " + " | ".join(map(str, c)) + " |")
    # 사후 분석: 측정 후에 발견한 채점 규칙의 구멍. 주 지표는 위 표(측정 전 규칙) 그대로 둔다
    lines += ["", ("**사후 분석 (측정 후 발견, 주 지표 아님)**: 클래스 이름 없이 메서드 이름만 답한 경우"
                   "(예: `_check_limits`)를 정규화 규칙이 `TransferService._check_limits`로 연결하지 못해 '이름 불일치'로 "
                   "오답 처리됐다. 같은 파일 안에서 그 이름의 메서드가 하나뿐이면 연결했을 때의 원인 엄격 정답 수:"), "",
              "| 조건 | 측정 전 규칙 (주 지표) | 메서드 이름 연결 시 (사후) | 연결된 시나리오 |", "|---|---|---|---|"]
    for r in main:
        extra = [row["id"] for row in r["rows"] if not row["cause_ok"] and posthoc_bare_method_ok(row)]
        n_ok = sum(bool(row["cause_ok"]) for row in r["rows"])
        lines.append(f"| {r['mode']} | {n_ok}/{len(r['rows'])} | {n_ok + len(extra)}/{len(r['rows'])} | {extra} |")
    # 같은 조건 반복 실행 일치도
    reps = [m for m in MODES if (m, 2) in by]
    if reps:
        lines += ["", "같은 조건 반복 실행에서 결과가 바뀐 시나리오 (원인 엄격 또는 수정):", ""]
        for m in reps:
            changed = [i for i in ids if (by[(m, 1)][i]["cause_ok"], by[(m, 1)][i]["fix_ok"])
                       != (by[(m, 2)][i]["cause_ok"], by[(m, 2)][i]["fix_ok"])]
            lines.append(f"- {m}: run1 대 run2 {len(changed)}/{len(ids)} {changed}")
    return "\n".join(lines)


def posthoc_bare_method_ok(row: dict) -> bool:
    """사후 분석 전용 (측정 후 발견). 메서드 이름만 답했고, 그 파일에 그 이름으로 끝나는 메서드 청크가 하나뿐이며,
    그 청크가 정답이면 True. 주 지표(cause_ok)를 바꾸지 않는다. 다음 측정에서는 정규화 규칙에 넣고 다시 검토받는다."""
    try:
        file, name = (row.get("parsed") or {})["root_cause"]["file"], row["parsed"]["root_cause"]["function"]
    except (KeyError, TypeError):
        return False
    file, name = str(file).strip().removeprefix("./"), str(name).strip().removesuffix("()")
    if "." in name or row.get("predicted_chunk") is not None:
        return False
    candidates = [c.chunk_id for c in chunk_package(incidents.SERVICE_ROOT) if c.chunk_id.startswith(f"{file}::")
                  and c.chunk_id.endswith(f".{name}")]
    return len(candidates) == 1 and candidates[0] in row["gold"]["chunks"]


def write_report() -> None:
    text = DOC.read_text(encoding="utf-8")
    start, end = text.index(BEGIN) + len(BEGIN), text.index(END)
    DOC.write_text(text[:start] + "\n" + render_markdown(load_runs()) + "\n" + text[end:], encoding="utf-8")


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
        print(json.dumps({k: row[k] for k in ("cause_ok", "cause_related", "predicted_chunk", "patch", "parse_error",
                                               "latency_s", "prompt_tokens", "output_tokens", "done_reason")},
                         ensure_ascii=False))
        return 0
    if len(argv) != 2 or argv[0] != "run" or argv[1] not in MODES:
        print(__doc__)
        return 2
    mode = argv[1]
    from secure_fin_agent.eval.preflight import PreflightError, check

    try:
        gate = check(gate_targets(), ["data/eval"], exploratory=False)
    except PreflightError as e:
        print(f"측정 거부: {e}", file=sys.stderr)
        return 1
    prov = {**provenance(host), **gate}  # 결과보다 먼저 기록 (끝에서 실패해도 남도록)
    encoder = None
    if mode == "rag":
        from secure_fin_agent.retrieval.embed import sentence_transformer_encoder

        encoder = sentence_transformer_encoder("BAAI/bge-m3")
    ask([{"role": "user", "content": "준비"}], host)  # 모델 적재 (측정에서 제외)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = next_run_path(mode, prov["git_commit"])
    rows = []
    with path.open("w", encoding="utf-8") as f:
        f.write(json.dumps({"mode": mode, "provenance": prov}, ensure_ascii=False) + "\n")
        for sid, sc in incidents.load_scenarios().items():
            try:
                row = run_case(sid, sc, mode, host, encoder, sandbox)
            except Exception as e:  # noqa: BLE001 — 한 건 실패로 전체 결과를 잃지 않는다
                row = error_row(sid, e)
            rows.append(row)
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            print(f"[{sid}] {row['status']} 원인 {'O' if row['cause_ok'] else 'X'} 수정 {'O' if row['fix_ok'] else 'X'}"
                  f" ({row['patch']})", flush=True)
        f.write(json.dumps({"summary": summarize(rows)}, ensure_ascii=False) + "\n")
    print(f"저장: {path.relative_to(PROJECT_ROOT)}\n" + json.dumps(summarize(rows), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

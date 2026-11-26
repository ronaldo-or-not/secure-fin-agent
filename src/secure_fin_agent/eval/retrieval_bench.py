"""검색 성능 측정 (Day 5).

과제
- code: 장애 증상(알림·민원 문구) → **버그가 심어진** 서비스 코드에서 원인 함수 찾기.
  시나리오마다 서비스 복사본에 버그를 심고 그 코드를 색인한다 (Agent가 실제로 검색할 코드).
  정답 = scenarios.yaml 의 root_cause (검색 실험 전에 이미 정해져 있던 값).
- law: 실무 질문 → 조문 찾기. 정답 = eval/retrieval/law_queries.yaml (결과 보기 전에 작성).

지표: Hit@1, Hit@5(정답 중 하나라도 상위 k개 안), MRR(첫 정답 순위의 역수). 질의 1개 = 1/11.
결과 파일에 git 커밋, 작업 트리 변경 여부, 정답 파일 SHA-256, 패키지 버전, 실제로 읽은 모델 커밋을 남기고,
질의마다 전체 순위(상위 DEPTH개)를 저장해서 사후 분석(후보 수를 맞춘 비교, RRF 손 계산)을 결과 파일만으로 재현할 수 있게 한다.

정답 버전
- v1 (Day 5 첫 측정, data/eval/retrieval/v1/): 코드 정답 = scenarios.yaml root_cause 함수의 청크
- v2 (현재): 코드 정답 = **버그 주입으로 텍스트가 바뀐 청크** (기계적으로 생성). v1은 시나리오 01에서 실제로 바뀐 곳
  (세율 상수가 있는 <module>)이 아니라 그 상수를 쓰는 함수를 정답으로 둬서, 바뀐 곳을 1위로 찾은 검색이 오답 처리됐다.
  법령 정답은 바꾸지 않았다 (law_queries.yaml 그대로).
문서의 표는 손으로 옮기지 않고 render_markdown()으로 결과 파일에서 생성한다 (tests/test_doc_numbers.py가 대조).

    uv run python -m secure_fin_agent.eval.retrieval_bench bm25
    uv run python -m secure_fin_agent.eval.retrieval_bench vector BAAI/bge-m3     # 임베딩 모델 필요 (GPU 서버)
    uv run python -m secure_fin_agent.eval.retrieval_bench hybrid BAAI/bge-m3
    uv run python -m secure_fin_agent.eval.retrieval_bench report     # 결과 파일 → docs/embedding-benchmark.md 표
    ... --exploratory   # 관문(커밋·설계 검토)을 건너뛴 탐색 실행. 결과는 exploratory/ 에만, 문서 표에 안 들어감

측정 전 관문: eval/preflight.py (미커밋 변경 거부, 현재 정답·코드 해시에 대한 설계 검토 기록 필요)
"""
from __future__ import annotations

import hashlib
import json
import platform
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

import yaml

from secure_fin_agent.config import PROJECT_ROOT
from secure_fin_agent.eval import incidents
from secure_fin_agent.eval.metrics import mean, reciprocal_rank
from secure_fin_agent.ingest.code_chunker import chunk_id_for, chunk_package
from secure_fin_agent.ingest.legal_parser import parse_law_xml
from secure_fin_agent.retrieval.bm25 import BM25Index
from secure_fin_agent.retrieval.hybrid import HybridIndex
from secure_fin_agent.schema import Chunk

# 내부망(GPU 서버)은 번들로 반입한 data/inbox, 수집망(Mac)은 data/raw. 내용이 같은지는 law_corpus_sha256으로 확인한다
_LAW_SUBDIR = Path("law") / "20261125"
LAW_DIR = next((d for d in (PROJECT_ROOT / "data" / "inbox" / _LAW_SUBDIR, PROJECT_ROOT / "data" / "raw" / _LAW_SUBDIR)
                if d.exists()), PROJECT_ROOT / "data" / "raw" / _LAW_SUBDIR)
LAW_QUERIES = PROJECT_ROOT / "eval" / "retrieval" / "law_queries.yaml"
OUT_DIR = PROJECT_ROOT / "data" / "eval" / "retrieval"
DEPTH = 50
LABEL_VERSION = "v2"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _corpus_sha256() -> str:
    """법령 XML 파일 이름과 내용 전체의 해시. 기기마다 같은 코퍼스로 측정했는지 확인한다."""
    h = hashlib.sha256()
    for path in sorted(LAW_DIR.glob("*.xml")):
        h.update(path.name.encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def provenance() -> dict:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], check=True, cwd=PROJECT_ROOT, capture_output=True,
                              text=True).stdout.strip()

    return {
        "git_commit": git("rev-parse", "--short", "HEAD"),
        # 결과 폴더 자체는 제외한다 (이전 측정 결과 파일 때문에 항상 '변경 있음'으로 찍히지 않게)
        "git_dirty": bool(git("status", "--porcelain", "--", ".", ":(exclude)data/eval/retrieval")),
        "scenarios_sha256": _sha256(incidents.SCENARIOS_FILE),
        "law_queries_sha256": _sha256(LAW_QUERIES),
        "law_corpus_sha256": _corpus_sha256(),
        "label_version": LABEL_VERSION,
        "law_dir": LAW_DIR.relative_to(PROJECT_ROOT).as_posix(),
        "platform": f"{platform.system()} {platform.machine()}",
        "versions": {p: version(p) for p in ("rank-bm25", "kiwipiepy", "sentence-transformers", "torch",
                                             "transformers", "huggingface-hub")},
    }


def code_cases() -> list[dict]:
    """시나리오별 (질의, 정답 청크 id들, 버그 든 코드 청크 목록).

    정답(v2) = 깨끗한 코드와 비교해 텍스트가 바뀐 청크. root_cause 청크(v1 정답)는 참고용으로 함께 남기고,
    v1 정답이 바뀐 청크에 들어 있는지 기록한다 (01만 아님).
    """
    clean = {c.chunk_id: c.text for c in chunk_package(incidents.SERVICE_ROOT)}
    cases = []
    for sid, sc in incidents.load_scenarios().items():
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "svc"
            shutil.copytree(incidents.SERVICE_ROOT, root, ignore=incidents.WORKSPACE_IGNORE)
            incidents.apply_edits(sc, root)
            chunks = chunk_package(root)
        changed = sorted(c.chunk_id for c in chunks if clean.get(c.chunk_id) != c.text)
        if not changed:
            raise RuntimeError(f"{sid}: 버그를 심었는데 바뀐 청크가 없음")
        v1 = chunk_id_for(sc["root_cause"]["file"], sc["root_cause"]["function"], chunks)
        cases.append({"id": sid, "query": sc["symptom"], "gold": changed, "v1_gold": v1, "chunks": chunks})
    return cases


def law_corpus() -> list[Chunk]:
    return [c for x in sorted(LAW_DIR.glob("*.xml")) for c in parse_law_xml(x, x.stem.replace("_", " "))]


def law_cases() -> list[dict]:
    chunks = law_corpus()
    return [{"id": q["id"], "query": q["query"], "gold": q["gold"], "chunks": chunks}
            for q in yaml.safe_load(LAW_QUERIES.read_text(encoding="utf-8"))["queries"]]


def make_index(method: str, chunks: list[Chunk], encoder=None, model: str | None = None):
    if method == "bm25":
        return BM25Index(chunks)
    from secure_fin_agent.retrieval.embed import VectorIndex

    vector = VectorIndex(chunks, encoder, model)
    return vector if method == "vector" else HybridIndex(BM25Index(chunks), vector, depth=DEPTH)


def row_metrics(ranking: list[str], gold: list[str]) -> dict:
    rank = next((i for i, c in enumerate(ranking, 1) if c in gold), None)
    return {"rank": rank, "hit@1": float(rank == 1), "hit@5": float(rank is not None and rank <= 5),
            "rr": reciprocal_rank(ranking, gold)}


def summarize(rows: list[dict], corpus_size: int) -> dict:
    return {"n": len(rows), "hit@1": round(mean([r["hit@1"] for r in rows]), 3),
            "hit@5": round(mean([r["hit@5"] for r in rows]), 3), "mrr": round(mean([r["rr"] for r in rows]), 3),
            "corpus_size": corpus_size}


def evaluate(task: str, cases: list[dict], method: str, encoder=None, model: str | None = None) -> dict:
    rows, cache = [], {}
    for case in cases:
        key = id(case["chunks"])  # 법령 과제는 모든 질의가 같은 코퍼스를 쓰므로 색인을 한 번만 만든다
        if key not in cache:
            cache[key] = make_index(method, case["chunks"], encoder, model)
        ranking = cache[key].search(case["query"], DEPTH)
        row = {"id": case["id"], "gold": case["gold"], **row_metrics(ranking, case["gold"]), "ranking": ranking}
        if "v1_gold" in case:
            row["v1_gold"] = case["v1_gold"]
        rows.append(row)
    prov = provenance()
    if encoder is not None:
        # 요청한 값이 아니라 실제로 읽은 모델의 값을 기록한다
        prov.update(model_revision=getattr(encoder, "revision", None),
                    max_seq_length=getattr(encoder, "max_seq_length", None), device=getattr(encoder, "device", None))
    return {"task": task, "method": method, "model": model, "summary": summarize(rows, len(cases[0]["chunks"])),
            "rows": rows, "provenance": prov}


def result_name(task: str, method: str, model: str | None) -> str:
    return f"{task}__{method}" + (f"__{model.split('/')[-1]}" if model else "")


def render_markdown(results: list[dict]) -> str:
    """결과 파일들로 문서용 표를 만든다. 문서에는 이 출력만 붙인다."""
    lines = ["| 과제 | 방법 | 임베딩 | Hit@1 | Hit@5 | MRR | 질의 수 | 코퍼스 | 측정 커밋 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in sorted(results, key=lambda r: (r["task"], r["method"], r["model"] or "")):
        s, p = r["summary"], r["provenance"]
        commit = p["git_commit"] + (" (미커밋 변경 있음)" if p["git_dirty"] else "")
        lines.append(f"| {r['task']} | {r['method']} | {r['model'] or '-'} | {s['hit@1']:.3f} | {s['hit@5']:.3f} "
                     f"| {s['mrr']:.3f} | {s['n']} | {s['corpus_size']} | {commit} |")
    lines += ["", "후보 수를 맞춘 비교 (적중 질의 수 / 11). 합집합은 두 검색기 상위 k개씩, 단독은 상위 2k개:", "",
              "| 과제 | 임베딩 | BM25 단독 6 | 벡터 단독 6 | 합집합 3+3 | BM25 단독 10 | 벡터 단독 10 | 합집합 5+5 |",
              "|---|---|---|---|---|---|---|---|"]
    by = {(r["task"], r["method"], r["model"]): r for r in results}
    for (task, method, model), vec in sorted(by.items(), key=lambda x: (x[0][0], x[0][2] or "")):
        bm = by.get((task, "bm25", None))
        if method != "vector" or bm is None:
            continue
        cells = [budget_hits(bm, None, 6), budget_hits(vec, None, 6), budget_hits(bm, vec, 3),
                 budget_hits(bm, None, 10), budget_hits(vec, None, 10), budget_hits(bm, vec, 5)]
        lines.append(f"| {task} | {model} | " + " | ".join(str(c) for c in cells) + " |")
    return "\n".join(lines)


def budget_hits(a: dict, b: dict | None, k: int) -> int:
    """a의 상위 k개(b가 있으면 a 상위 k개 ∪ b 상위 k개)에 정답이 하나라도 든 질의 수."""
    rows_b = {r["id"]: r for r in b["rows"]} if b else {}
    count = 0
    for r in a["rows"]:
        cand = set(r["ranking"][:k]) | (set(rows_b[r["id"]]["ranking"][:k]) if b else set())
        count += bool(cand & set(r["gold"]))
    return count


DOC = PROJECT_ROOT / "docs" / "embedding-benchmark.md"
BEGIN, END = "<!-- 결과표 시작: retrieval_bench report 가 생성, 손으로 고치지 말 것 -->", "<!-- 결과표 끝 -->"


def write_report(doc: Path = DOC) -> str:
    """문서의 표시 구간을 결과 파일로 다시 만든다."""
    text = doc.read_text(encoding="utf-8")
    start, end = text.index(BEGIN) + len(BEGIN), text.index(END)
    new = text[:start] + "\n" + render_markdown(load_results()) + "\n" + text[end:]
    doc.write_text(new, encoding="utf-8")
    return new


def load_results() -> list[dict]:
    """현재 정답 버전의 결과만 읽는다 (이전 버전은 하위 폴더에 보관)."""
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(OUT_DIR.glob("*.json"))]


def main(argv: list[str]) -> int:
    if argv == ["report"]:
        write_report()
        print(f"표 갱신: {DOC.relative_to(PROJECT_ROOT)}")
        return 0
    exploratory = "--exploratory" in argv
    argv = [a for a in argv if a != "--exploratory"]
    if not argv or argv[0] not in {"bm25", "vector", "hybrid"} or (argv[0] != "bm25" and len(argv) != 2):
        print(__doc__)
        return 2
    method, model = argv[0], (argv[1] if len(argv) == 2 else None)
    from secure_fin_agent.eval.preflight import PreflightError, check

    try:
        gate = check([LAW_QUERIES, incidents.SCENARIOS_FILE, Path(__file__)], ["data/eval/retrieval"], exploratory)
    except PreflightError as e:
        print(f"측정 거부: {e}", file=sys.stderr)
        return 1
    out_dir = OUT_DIR / "exploratory" if exploratory else OUT_DIR
    encoder = None
    if model:
        from secure_fin_agent.retrieval.embed import sentence_transformer_encoder

        encoder = sentence_transformer_encoder(model)
    out_dir.mkdir(parents=True, exist_ok=True)
    for task, cases in (("code", code_cases()), ("law", law_cases())):
        res = evaluate(task, cases, method, encoder, model)
        res["provenance"].update(gate)
        (out_dir / f"{result_name(task, method, model)}.json").write_text(
            json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        s = res["summary"]
        print(f"{task:<5} {method:<7} {model or '-':<32} Hit@1 {s['hit@1']:.3f}  Hit@5 {s['hit@5']:.3f}  "
              f"MRR {s['mrr']:.3f}  (n={s['n']}, 코퍼스 {s['corpus_size']})")
        misses = [f"{r['id']}(순위 {r['rank']})" for r in res["rows"] if not r["hit@5"]]
        print(f"       상위 5개 밖: {misses or '없음'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

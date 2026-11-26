"""검색 성능 측정 (Day 5).

과제
- code: 장애 증상(알림·민원 문구) → **버그가 심어진** 서비스 코드에서 원인 함수 찾기.
  시나리오마다 서비스 복사본에 버그를 심고 그 코드를 색인한다 (Agent가 실제로 검색할 코드).
  정답 = scenarios.yaml 의 root_cause (검색 실험 전에 이미 정해져 있던 값).
- law: 실무 질문 → 조문 찾기. 정답 = eval/retrieval/law_queries.yaml (결과 보기 전에 작성).

지표: Recall@1, Recall@5, MRR. 결과 파일에 git 커밋, 작업 트리 변경 여부, 정답 파일 SHA-256, 패키지 버전을 남긴다.
문서의 표는 손으로 옮기지 않고 render_markdown()으로 결과 파일에서 생성한다 (tests/test_doc_numbers.py가 대조).

    uv run python -m secure_fin_agent.eval.retrieval_bench bm25
    uv run python -m secure_fin_agent.eval.retrieval_bench vector BAAI/bge-m3     # 임베딩 모델 필요 (GPU 서버)
    uv run python -m secure_fin_agent.eval.retrieval_bench hybrid BAAI/bge-m3
    uv run python -m secure_fin_agent.eval.retrieval_bench report     # 결과 파일 → docs/embedding-benchmark.md 표
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

import yaml

from secure_fin_agent.config import PROJECT_ROOT
from secure_fin_agent.eval import incidents
from secure_fin_agent.eval.metrics import mean, recall_at_k, reciprocal_rank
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
        "versions": {p: version(p) for p in ("rank-bm25", "kiwipiepy", "sentence-transformers")},
    }


def code_cases() -> list[dict]:
    """시나리오별 (질의, 정답 청크 id, 버그 든 코드 청크 목록)."""
    cases = []
    for sid, sc in incidents.load_scenarios().items():
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "svc"
            shutil.copytree(incidents.SERVICE_ROOT, root, ignore=incidents.WORKSPACE_IGNORE)
            incidents.apply_edits(sc, root)
            chunks = chunk_package(root)
        gold = chunk_id_for(sc["root_cause"]["file"], sc["root_cause"]["function"], chunks)
        cases.append({"id": sid, "query": sc["symptom"], "gold": [gold], "chunks": chunks})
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


def evaluate(task: str, cases: list[dict], method: str, encoder=None, model: str | None = None) -> dict:
    rows, cache = [], {}
    for case in cases:
        key = id(case["chunks"])  # 법령 과제는 모든 질의가 같은 코퍼스를 쓰므로 색인을 한 번만 만든다
        if key not in cache:
            cache[key] = make_index(method, case["chunks"], encoder, model)
        ranked = cache[key].search(case["query"], DEPTH)
        rank = next((i for i, c in enumerate(ranked, 1) if c in case["gold"]), None)
        rows.append({"id": case["id"], "gold": case["gold"], "rank": rank, "top5": ranked[:5],
                     "r@1": recall_at_k(ranked, case["gold"], 1), "r@5": recall_at_k(ranked, case["gold"], 5),
                     "rr": reciprocal_rank(ranked, case["gold"])})
    summary = {"n": len(rows), "recall@1": round(mean([r["r@1"] for r in rows]), 3),
               "recall@5": round(mean([r["r@5"] for r in rows]), 3), "mrr": round(mean([r["rr"] for r in rows]), 3),
               "corpus_size": len(cases[0]["chunks"])}
    prov = provenance()
    if model:
        from secure_fin_agent.retrieval.embed import REVISIONS

        prov["model_revision"] = REVISIONS[model]
        prov["max_seq_length"] = 512
    return {"task": task, "method": method, "model": model, "summary": summary, "rows": rows, "provenance": prov}


def result_name(task: str, method: str, model: str | None) -> str:
    return f"{task}__{method}" + (f"__{model.split('/')[-1]}" if model else "")


def render_markdown(results: list[dict]) -> str:
    """결과 파일들로 문서용 표를 만든다. 문서에는 이 출력만 붙인다."""
    lines = ["| 과제 | 방법 | 임베딩 | Recall@1 | Recall@5 | MRR | 질의 수 | 코퍼스 | 측정 커밋 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in sorted(results, key=lambda r: (r["task"], r["method"], r["model"] or "")):
        s, p = r["summary"], r["provenance"]
        commit = p["git_commit"] + (" (미커밋 변경 있음)" if p["git_dirty"] else "")
        lines.append(f"| {r['task']} | {r['method']} | {r['model'] or '-'} | {s['recall@1']:.3f} | {s['recall@5']:.3f} "
                     f"| {s['mrr']:.3f} | {s['n']} | {s['corpus_size']} | {commit} |")
    return "\n".join(lines)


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
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(OUT_DIR.glob("*.json"))]


def main(argv: list[str]) -> int:
    if argv == ["report"]:
        write_report()
        print(f"표 갱신: {DOC.relative_to(PROJECT_ROOT)}")
        return 0
    if not argv or argv[0] not in {"bm25", "vector", "hybrid"} or (argv[0] != "bm25" and len(argv) != 2):
        print(__doc__)
        return 2
    method, model = argv[0], (argv[1] if len(argv) == 2 else None)
    encoder = None
    if model:
        from secure_fin_agent.retrieval.embed import sentence_transformer_encoder

        encoder = sentence_transformer_encoder(model)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for task, cases in (("code", code_cases()), ("law", law_cases())):
        res = evaluate(task, cases, method, encoder, model)
        (OUT_DIR / f"{result_name(task, method, model)}.json").write_text(
            json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        s = res["summary"]
        print(f"{task:<5} {method:<7} {model or '-':<32} R@1 {s['recall@1']:.3f}  R@5 {s['recall@5']:.3f}  "
              f"MRR {s['mrr']:.3f}  (n={s['n']}, 코퍼스 {s['corpus_size']})")
        misses = [f"{r['id']}(순위 {r['rank']})" for r in res["rows"] if not r["r@5"]]
        print(f"       상위 5개 밖: {misses or '없음'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

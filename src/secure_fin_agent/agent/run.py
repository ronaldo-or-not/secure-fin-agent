"""[서버] Agent를 PILOT 작업 공간에서 끝까지 돌린다 (형식·흐름 확인용, 결과는 exploratory/).

    python -m secure_fin_agent.agent.run pilot [--retrieval vector|bm25]

평가 시나리오 11개 측정은 Day 11에 관문(커밋·설계 검토 기록)을 거쳐서만 한다. 이 스크립트는 PILOT만 받는다.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from secure_fin_agent.agent.graph import run_agent
from secure_fin_agent.agent.llm import MODEL, ollama
from secure_fin_agent.agent.pilot import grade_pilot, prepare_pilot
from secure_fin_agent.agent.tools import AgentTools
from secure_fin_agent.config import PROJECT_ROOT, load_settings
from secure_fin_agent.eval.baseline import PILOT

OUT_DIR = PROJECT_ROOT / "data" / "eval" / "agent" / "exploratory"


def build_search(ws: Path, retrieval: str):
    from secure_fin_agent.mcp_server.search import EMBEDDING_MODEL, SearchIndex

    encoder = cache = None
    if retrieval == "vector":
        from secure_fin_agent.retrieval.embed import EmbeddingCache, sentence_transformer_encoder

        encoder = sentence_transformer_encoder(EMBEDDING_MODEL)
        cache = EmbeddingCache(Path(os.environ.get("SFA_EMBED_CACHE", PROJECT_ROOT / "data" / "index" / "embeddings")),
                               EMBEDDING_MODEL, encoder.revision,
                               encoder.max_seq_length)
    t = time.perf_counter()
    index = SearchIndex(ws, PROJECT_ROOT / "knowledge", None, retrieval, encoder, cache=cache)
    stats = {"seconds": round(time.perf_counter() - t, 2), "retrieval": retrieval}
    if cache is not None:
        stats.update(cache_hits=cache.hits, cache_misses=cache.misses)  # 마지막 코퍼스(지식베이스) 기준
    return index, stats


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("case", choices=["pilot"])
    p.add_argument("--retrieval", default="vector", choices=["vector", "bm25"])
    p.add_argument("--max-attempts", type=int, default=3)
    args = p.parse_args(argv)

    host = load_settings()["llm"]["host"]
    with tempfile.TemporaryDirectory() as tmp:
        ws = prepare_pilot(Path(tmp) / "ws")
        index, index_stats = build_search(ws, args.retrieval)
        tools = AgentTools(ws, search=index, sandbox_backend="bwrap")
        result = run_agent(PILOT["symptom"], ollama(host), tools, max_attempts=args.max_attempts)
        graded = grade_pilot(ws, sandbox_backend="bwrap") if result["diff"] else None
    commit = subprocess.run(["git", "rev-parse", "HEAD"], check=False, cwd=PROJECT_ROOT, capture_output=True, text=True).stdout.strip()
    record = {"case": "pilot", "model": MODEL, "commit": commit or None, "index": index_stats, **result,
              "hidden_grade": graded}
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"pilot-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: record[k] for k in ("status", "stop_reason", "root_cause", "repro_valid", "repro_attempts",
                                              "attempts", "totals", "hidden_grade", "index")}, ensure_ascii=False))
    print("단계:", [(s["node"], s["seconds"], s.get("valid", s.get("status", s.get("ok", "")))) for s in record["steps"]])
    print("기록:", out.relative_to(PROJECT_ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

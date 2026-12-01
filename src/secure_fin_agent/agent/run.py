"""[서버] Agent를 PILOT 또는 개발용 버그 작업 공간에서 끝까지 돌린다 (개발용, 결과는 exploratory/).

    python -m secure_fin_agent.agent.run pilot [--retrieval vector|bm25]
    python -m secure_fin_agent.agent.run dev --id dev1 [--tools guarded|plain]     # Day 16 개발용 버그 (agent/devbugs.py)

평가 시나리오 11개 측정은 Day 11에 관문(커밋·설계 검토 기록)을 거쳐서만 한다. 이 스크립트는 PILOT만 받는다.
"""
from __future__ import annotations

import argparse
import functools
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


@functools.lru_cache(maxsize=1)
def _shared_encoder(name: str):
    from secure_fin_agent.retrieval.embed import sentence_transformer_encoder
    return sentence_transformer_encoder(name)


def build_search(ws: Path, retrieval: str, reuse_encoder: bool = True):
    """reuse_encoder: 임베딩 모델을 프로세스 안에서 한 번만 올린다 (Day 20). 실행기는 장애마다 이 함수를 불러 모델을 매번 다시 올렸다.
    모델·가중치가 같으므로 검색 결과는 같다 (tests/test_index_reuse.py). 끄면 예전처럼 매번 올린다 (전후 측정용)."""
    from secure_fin_agent.mcp_server.search import EMBEDDING_MODEL, SearchIndex

    encoder = cache = None
    load_s = 0.0
    if retrieval == "vector":
        from secure_fin_agent.retrieval.embed import EmbeddingCache, sentence_transformer_encoder

        t0 = time.perf_counter()
        encoder = _shared_encoder(EMBEDDING_MODEL) if reuse_encoder else sentence_transformer_encoder(EMBEDDING_MODEL)
        load_s = time.perf_counter() - t0
        cache = EmbeddingCache(Path(os.environ.get("SFA_EMBED_CACHE", PROJECT_ROOT / "data" / "index" / "embeddings")),
                               EMBEDDING_MODEL, encoder.revision,
                               encoder.max_seq_length)
    t = time.perf_counter()
    index = SearchIndex(ws, PROJECT_ROOT / "knowledge", None, retrieval, encoder, cache=cache)
    stats = {"seconds": round(time.perf_counter() - t, 2), "retrieval": retrieval, "encoder_seconds": round(load_s, 2)}
    if cache is not None:
        stats.update(cache_hits=cache.hits, cache_misses=cache.misses)  # 마지막 코퍼스(지식베이스) 기준
    return index, stats


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("case", choices=["pilot", "dev"])
    p.add_argument("--id", help="dev: 개발용 버그 id")
    p.add_argument("--tools", default="guarded", choices=["guarded", "plain"], help="정책 계층(Day 13) 포함 여부")
    p.add_argument("--revision", action="store_true", help="재현 테스트 다시 쓰기(Day 16, 기본 꺼짐) 켜기")
    p.add_argument("--strict-find", action="store_true", help="주석·공백만 다른 find 허용(Day 16, 기본 켜짐) 끄기")
    p.add_argument("--retrieval", default="vector", choices=["vector", "bm25"])
    p.add_argument("--max-attempts", type=int, default=3)
    args = p.parse_args(argv)

    host = load_settings()["llm"]["host"]
    from secure_fin_agent.agent.devbugs import BY_ID, grade_dev, prepare_dev
    from secure_fin_agent.agent.policy import GuardedTools

    if args.case == "dev" and args.id not in BY_ID:
        p.error(f"--id는 {sorted(BY_ID)} 중 하나")
    with tempfile.TemporaryDirectory() as tmp:
        ws = prepare_pilot(Path(tmp) / "ws") if args.case == "pilot" else prepare_dev(args.id, Path(tmp) / "ws")
        symptom = PILOT["symptom"] if args.case == "pilot" else BY_ID[args.id]["symptom"]
        index, index_stats = build_search(ws, args.retrieval)
        cls = GuardedTools if args.tools == "guarded" else AgentTools
        tools = cls(ws, search=index, sandbox_backend="bwrap", tolerant_find=not args.strict_find)
        result = run_agent(symptom, ollama(host), tools, max_attempts=args.max_attempts, repro_revision=args.revision)
        if args.tools == "guarded":
            result["policy_denied"] = [d.as_dict() for d in tools.decisions if not d.allowed]
        if not result["diff"]:
            graded = None
        elif args.case == "pilot":
            graded = grade_pilot(ws, sandbox_backend="bwrap")
        else:
            graded = grade_dev(args.id, ws, sandbox_backend="bwrap")
    commit = subprocess.run(["git", "rev-parse", "HEAD"], check=False, cwd=PROJECT_ROOT, capture_output=True, text=True).stdout.strip()
    case = args.case if args.case == "pilot" else args.id
    record = {"case": case, "tools": args.tools, "repro_revision": args.revision, "tolerant_find": not args.strict_find, "model": MODEL, "commit": commit or None, "index": index_stats, **result,
              "hidden_grade": graded}
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{case}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: record[k] for k in ("status", "stop_reason", "root_cause", "repro_valid", "repro_attempts",
                                              "attempts", "totals", "hidden_grade", "index")}, ensure_ascii=False))
    print("단계:", [(s["node"], s["seconds"], s.get("valid", s.get("status", s.get("ok", "")))) for s in record["steps"]])
    print("기록:", out.relative_to(PROJECT_ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

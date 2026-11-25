"""kiwipiepy 형태소 분석 기반 BM25. 법률 용어·조항 번호의 정확 일치를 잡는다. (Day 5)"""
from __future__ import annotations

from secure_fin_agent.schema import Chunk


def build_bm25_index(chunks: list[Chunk]) -> None:
    raise NotImplementedError("Day 5")


def bm25_search(query: str, top_k: int) -> list[str]:
    """chunk_id 목록을 점수 순으로 돌려준다."""
    raise NotImplementedError("Day 5")

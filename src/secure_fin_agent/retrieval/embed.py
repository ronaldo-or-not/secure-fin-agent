"""임베딩 생성과 Qdrant 로컬 저장. 모델은 models/embeddings 에서만 로드 (오프라인). (Day 5)"""
from __future__ import annotations

from secure_fin_agent.schema import Chunk


def build_vector_index(chunks: list[Chunk], model_name: str) -> None:
    raise NotImplementedError("Day 5")


def vector_search(query: str, top_k: int) -> list[str]:
    """chunk_id 목록을 유사도 순으로 돌려준다."""
    raise NotImplementedError("Day 5")

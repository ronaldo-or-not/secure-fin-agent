"""검색 평가 지표."""
from __future__ import annotations


def recall_at_k(retrieved: list[str], gold: list[str], k: int) -> float:
    """정답 중 상위 k개 안에 들어온 비율."""
    if not gold:
        return 0.0
    top = set(retrieved[:k])
    return sum(1 for g in gold if g in top) / len(gold)


def reciprocal_rank(retrieved: list[str], gold: list[str]) -> float:
    """첫 번째 정답의 순위 역수. 정답이 없으면 0."""
    gold_set = set(gold)
    for rank, item in enumerate(retrieved, start=1):
        if item in gold_set:
            return 1.0 / rank
    return 0.0


def mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0

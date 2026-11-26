"""하이브리드 검색: BM25 + 벡터 결과를 RRF(Reciprocal Rank Fusion)로 결합."""
from __future__ import annotations

from collections import defaultdict


def rrf_fuse(rankings: list[list[str]], k: int = 60, top_n: int | None = None) -> list[tuple[str, float]]:
    """여러 검색 결과 순위를 RRF로 합친다.

    점수 = Σ 1 / (k + 순위). 검색기마다 점수 척도가 달라도 순위만 쓰므로 정규화가 필요 없다.
    점수가 같으면 id 순으로 정렬해 결과를 결정적으로 만든다.
    """
    scores: dict[str, float] = defaultdict(float)
    for ranking in rankings:
        for rank, doc_id in enumerate(dict.fromkeys(ranking), start=1):
            scores[doc_id] += 1.0 / (k + rank)
    fused = sorted(scores.items(), key=lambda x: (-x[1], x[0]))
    return fused[:top_n] if top_n is not None else fused


class HybridIndex:
    """BM25 + 벡터 결과를 RRF로 합친다. 각 검색기에서 depth개씩 뽑아 합친 뒤 top_k를 돌려준다."""

    def __init__(self, bm25, vector, k: int = 60, depth: int = 50):
        self.bm25, self.vector, self.k, self.depth = bm25, vector, k, depth

    def search(self, query: str, top_k: int) -> list[str]:
        rankings = [self.bm25.search(query, self.depth), self.vector.search(query, self.depth)]
        return [doc for doc, _ in rrf_fuse(rankings, k=self.k, top_n=top_k)]

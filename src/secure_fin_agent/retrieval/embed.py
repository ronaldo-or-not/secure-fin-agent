"""임베딩 벡터 검색. 모델은 로컬 경로(models/embeddings) 또는 허깅페이스 캐시에서만 읽는다 (내부망 오프라인).

청크 수천 개 규모라 벡터 DB 없이 정규화한 벡터의 내적(코사인)으로 전수 검색한다. 결과가 정확하고(근사 없음) 재현 가능하다.
규모가 커지면 Qdrant로 바꾼다 (ADR-006).

모델마다 입력 형식이 다르다. 틀리면 에러 없이 성능만 떨어지므로 표로 고정한다.
- multilingual-e5: 질의는 "query: ", 문서는 "passage: " 접두어가 필요 (모델 카드)
- bge-m3, KURE-v1(bge-m3 기반): 접두어 없음
"""
from __future__ import annotations

from collections.abc import Callable

import numpy as np

from secure_fin_agent.schema import Chunk

PREFIXES: dict[str, tuple[str, str]] = {
    "intfloat/multilingual-e5-large": ("query: ", "passage: "),
    "BAAI/bge-m3": ("", ""),
    "nlpai-lab/KURE-v1": ("", ""),
}

Encoder = Callable[[list[str]], np.ndarray]


def sentence_transformer_encoder(model_name: str, device: str | None = None, max_seq_length: int = 512) -> Encoder:
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_name, device=device)
    model.max_seq_length = max_seq_length

    def encode(texts: list[str]) -> np.ndarray:
        return model.encode(texts, batch_size=16, normalize_embeddings=True, convert_to_numpy=True)

    return encode


class VectorIndex:
    def __init__(self, chunks: list[Chunk], encoder: Encoder, model_name: str):
        if model_name not in PREFIXES:
            raise ValueError(f"입력 형식(접두어)이 정의되지 않은 모델: {model_name}")
        self.query_prefix, passage_prefix = PREFIXES[model_name]
        self.ids = [c.chunk_id for c in chunks]
        self.encoder = encoder
        self.matrix = self._normalize(encoder([passage_prefix + c.text for c in chunks]))

    @staticmethod
    def _normalize(m: np.ndarray) -> np.ndarray:
        m = np.asarray(m, dtype=np.float32)
        return m / np.clip(np.linalg.norm(m, axis=1, keepdims=True), 1e-12, None)

    def search(self, query: str, top_k: int) -> list[str]:
        q = self._normalize(self.encoder([self.query_prefix + query]))[0]
        scores = self.matrix @ q
        order = sorted(range(len(self.ids)), key=lambda i: (-float(scores[i]), self.ids[i]))
        return [self.ids[i] for i in order[:top_k]]

"""임베딩 벡터 검색. 모델은 허깅페이스 캐시에서 고정한 커밋만 읽는다 (내부망 오프라인, 받기는 download()).

청크 수천 개 규모라 벡터 DB 없이 정규화한 벡터의 내적(코사인)으로 전수 검색한다. 결과가 정확하고(근사 없음) 재현 가능하다.
규모가 커지면 Qdrant로 바꾼다 (ADR-006).

모델마다 입력 형식이 다르다. 틀리면 에러 없이 성능만 떨어지므로 표로 고정한다.
- multilingual-e5: 질의는 "query: ", 문서는 "passage: " 접두어가 필요 (모델 카드)
- bge-m3, KURE-v1(bge-m3 기반): 접두어 없음
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import numpy as np

from secure_fin_agent.schema import Chunk

PREFIXES: dict[str, tuple[str, str]] = {
    "intfloat/multilingual-e5-large": ("query: ", "passage: "),
    "BAAI/bge-m3": ("", ""),
    "nlpai-lab/KURE-v1": ("", ""),
}

# 허깅페이스 저장소 커밋을 40자리 전체 해시로 고정한다 (2026-11-26 기준 최신).
# 처음에는 10자리로 줄여 적었는데, 허깅페이스 캐시는 짧은 해시를 커밋이 아니라 '별칭(refs)'으로 저장한다.
# 별칭은 다른 커밋을 가리키게 바뀔 수 있어서 고정이 아니다 (Day 5 적대적 검토에서 재현).
REVISIONS: dict[str, str] = {
    "BAAI/bge-m3": "5617a9f61b028005a4858fdac845db406aefb181",
    "nlpai-lab/KURE-v1": "444abe2a0ef1d6fd226b31de0b94133430b4de8e",
    "intfloat/multilingual-e5-large": "3d7cfbdacd47fdda877c5cd8a79fbcc4f2a574f3",
}
# 받을 파일만 지정한다 (e5 저장소는 형식별 사본 때문에 전체 9.56GB)
WEIGHT_FILES: dict[str, str] = {
    "BAAI/bge-m3": "pytorch_model.bin",
    "nlpai-lab/KURE-v1": "model.safetensors",
    "intfloat/multilingual-e5-large": "model.safetensors",
}

Encoder = Callable[[list[str]], np.ndarray]


def download(model_name: str) -> str:
    """고정한 커밋의 필요한 파일만 받는다 (수집망 역할). 받은 로컬 경로를 돌려준다."""
    from huggingface_hub import snapshot_download

    return snapshot_download(model_name, revision=REVISIONS[model_name],
                             allow_patterns=["*.json", "*.model", "*.txt", "1_Pooling/*", WEIGHT_FILES[model_name]])


class SentenceTransformerEncoder:
    """고정한 커밋의 모델을 로컬 캐시에서만 읽는다. 실제로 읽은 커밋·입력 길이·장치를 속성으로 남긴다 (결과 기록용)."""

    def __init__(self, model_name: str, device: str | None = None, max_seq_length: int = 512):
        from huggingface_hub import snapshot_download
        from sentence_transformers import SentenceTransformer

        path = Path(snapshot_download(model_name, revision=REVISIONS[model_name], local_files_only=True,
                                      allow_patterns=["*.json", "*.model", "*.txt", "1_Pooling/*",
                                                      WEIGHT_FILES[model_name]]))
        if path.name != REVISIONS[model_name]:
            raise RuntimeError(f"읽은 스냅샷 {path.name}이 고정한 커밋과 다름")
        self.model = SentenceTransformer(str(path), device=device)
        self.model.max_seq_length = max_seq_length
        self.model_name, self.revision = model_name, path.name
        self.max_seq_length = self.model.max_seq_length
        self.device = str(self.model.device)

    def __call__(self, texts: list[str]) -> np.ndarray:
        return self.model.encode(texts, batch_size=16, normalize_embeddings=True, convert_to_numpy=True)


def sentence_transformer_encoder(model_name: str, device: str | None = None,
                                 max_seq_length: int = 512) -> SentenceTransformerEncoder:
    return SentenceTransformerEncoder(model_name, device, max_seq_length)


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

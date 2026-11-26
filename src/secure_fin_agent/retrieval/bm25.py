"""BM25 검색. 한국어는 kiwipiepy 형태소, 코드 식별자는 단어 단위로 쪼개서 색인한다.

- 한국어: 명사·동사·형용사 어간·어근·외국어·숫자만 남긴다 (조사·어미 제외). "한도가" → "한도"
- 식별자: `free_interbank_per_month` → free, interbank, per, month + 원형, `FxRates` → fx, rates + 원형
- 조항 번호: "제149조의3" → 제149조의3 (붙여서 하나로). 정확 일치가 중요하다.
"""
from __future__ import annotations

import re
from functools import lru_cache

from rank_bm25 import BM25Okapi

from secure_fin_agent.schema import Chunk

_ARTICLE = re.compile(r"제\s*\d+\s*조(?:\s*의\s*\d+)?")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CAMEL = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")
KEEP_TAGS = ("NN", "VV", "VA", "XR", "SL", "SN", "SH")


@lru_cache(maxsize=1)
def _kiwi():
    from kiwipiepy import Kiwi

    return Kiwi()


def _identifier_tokens(word: str) -> list[str]:
    parts = [p.lower() for piece in word.split("_") if piece for p in _CAMEL.findall(piece)]
    whole = word.lower().strip("_")
    return [*parts, whole] if whole and whole not in parts else parts


def tokenize(text: str) -> list[str]:
    tokens = [re.sub(r"\s+", "", m.group()) for m in _ARTICLE.finditer(text)]
    rest = _ARTICLE.sub(" ", text)
    for m in _IDENT.finditer(rest):
        tokens += _identifier_tokens(m.group())
    korean = _IDENT.sub(" ", rest)
    tokens += [t.form for t in _kiwi().tokenize(korean) if t.tag.startswith(KEEP_TAGS)]
    return tokens


class BM25Index:
    def __init__(self, chunks: list[Chunk]):
        if not chunks:
            raise ValueError("빈 색인")
        self.ids = [c.chunk_id for c in chunks]
        self._bm25 = BM25Okapi([tokenize(c.text) for c in chunks])

    def search(self, query: str, top_k: int) -> list[str]:
        scores = self._bm25.get_scores(tokenize(query))
        order = sorted(range(len(self.ids)), key=lambda i: (-scores[i], self.ids[i]))
        return [self.ids[i] for i in order[:top_k]]

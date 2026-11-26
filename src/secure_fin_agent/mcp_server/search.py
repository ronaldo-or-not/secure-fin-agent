"""MCP 검색 툴의 색인. Day 5 측정 결과를 따른다 (docs/embedding-benchmark.md).

- 법령: 질의에 "법령명 제N조(의M)"이 있으면 그 조문을 먼저 정확히 찾아 맨 앞에 둔다 (평가 질의에는 조문 번호가 없었으므로
  측정과 무관한 결정적 규칙). 나머지는 벡터(bge-m3) 검색 (자연어 질의 11개에서 BM25보다 2개 더 찾음, 통계적으로는 구분 불가)
- 코드: BM25와 벡터 결과를 **합치지 않고 따로** 준다. 둘이 서로 다른 시나리오를 찾았고 RRF로 합치면 오히려 나빠졌다
- 런북·과거 장애 보고서: 측정하지 않았다. 코드와 같이 두 결과를 따로 준다 (어느 하나를 고를 근거가 없으므로)

retrieval="bm25" 는 임베딩 모델이 없는 개발 PC용이다. 이때 결과의 method가 bm25로 표시된다.
retrieval="vector" 인데 인코더가 없으면 시작 단계에서 실패한다 (조용히 BM25로 바꾸지 않음).
"""
from __future__ import annotations

import re
from pathlib import Path

from secure_fin_agent.ingest.code_chunker import chunk_package
from secure_fin_agent.ingest.doc_chunker import chunk_markdown
from secure_fin_agent.ingest.legal_parser import parse_law_xml
from secure_fin_agent.ingest.loaders import load_dir
from secure_fin_agent.retrieval.bm25 import BM25Index
from secure_fin_agent.retrieval.embed import VectorIndex
from secure_fin_agent.schema import Chunk

MAX_TEXT = 1200
EMBEDDING_MODEL = "BAAI/bge-m3"


def _item(c: Chunk) -> dict:
    out = {"id": c.chunk_id, "title": c.title or c.chunk_id, "text": c.text[:MAX_TEXT],
           "truncated": len(c.text) > MAX_TEXT}
    if c.kind == "law":
        out.update(citation=c.chunk_id, effective_date=str(c.effective_date) if c.effective_date else None)
    return out


class _Corpus:
    def __init__(self, chunks: list[Chunk], encoder, model: str):
        if not chunks:
            raise ValueError("빈 코퍼스")
        self.by_id = {c.chunk_id: c for c in chunks}
        self.bm25 = BM25Index(chunks)
        self.vector = VectorIndex(chunks, encoder, model) if encoder is not None else None

    def keyword(self, q: str, k: int) -> list[dict]:
        return [_item(self.by_id[i]) for i in self.bm25.search(q, k)]

    def semantic(self, q: str, k: int) -> list[dict]:
        return [_item(self.by_id[i]) for i in self.vector.search(q, k)]


class SearchIndex:
    def __init__(self, workspace: Path, knowledge_dir: Path, law_dir: Path | None, retrieval: str,
                 encoder=None, model: str = EMBEDDING_MODEL):
        if retrieval not in {"vector", "bm25"}:
            raise ValueError(f"retrieval은 vector 또는 bm25: {retrieval!r}")
        if retrieval == "vector" and encoder is None:
            raise ValueError("retrieval=vector 인데 임베딩 인코더가 없음 (조용히 BM25로 바꾸지 않는다)")
        enc = encoder if retrieval == "vector" else None
        self.retrieval = retrieval
        self.code = _Corpus(chunk_package(workspace), enc, model)
        docs = load_dir(knowledge_dir / "runbooks") + load_dir(knowledge_dir / "incidents")
        self.knowledge = _Corpus([c for d in docs for c in chunk_markdown(d)], enc, model)
        laws = [c for x in sorted(law_dir.glob("*.xml")) for c in parse_law_xml(x, x.stem.replace("_", " "))] \
            if law_dir and law_dir.exists() else []
        self.laws = _Corpus(laws, enc, model) if laws else None

    def _both(self, corpus: _Corpus, q: str, k: int) -> dict:
        out = {"keyword_matches": corpus.keyword(q, k), "method": self.retrieval}
        if corpus.vector is not None:
            out["semantic_matches"] = corpus.semantic(q, k)
        return out

    def search_code(self, q: str, k: int) -> dict:
        return self._both(self.code, q, k)

    def search_knowledge(self, q: str, k: int) -> dict:
        return self._both(self.knowledge, q, k)

    def exact_citations(self, q: str) -> list[str]:
        """질의 속 "법령명 제N조(의M)" 인용을 조문 id로 바꾼다. 법령명은 긴 것부터 맞춘다 (소득세법 시행령 > 소득세법)."""
        names = sorted({c.law_name for c in self.laws.by_id.values() if c.law_name}, key=len, reverse=True)
        found, taken = [], [False] * len(q)
        for name in names:
            pat = re.escape(name).replace(r"\ ", r"\s*") + r"\s*제\s*(\d+)\s*조(?:\s*의\s*(\d+))?"
            for m in re.finditer(pat, q):
                if any(taken[m.start():m.end()]):
                    continue
                taken[m.start():m.end()] = [True] * (m.end() - m.start())
                cid = f"{name} 제{m.group(1)}조" + (f"의{m.group(2)}" if m.group(2) else "")
                if cid in self.laws.by_id and cid not in found:
                    found.append(cid)
        return found

    def search_regulation(self, q: str, k: int) -> dict:
        if self.laws is None:
            raise ValueError("법령 데이터 없음 (반입 필요)")
        exact = self.exact_citations(q)
        rest = self.laws.semantic(q, k) if self.laws.vector is not None else self.laws.keyword(q, k)
        results = [{**_item(self.laws.by_id[c]), "exact_citation": True} for c in exact]
        results += [r for r in rest if r["id"] not in exact]
        return {"results": results[:max(k, len(exact))], "method": "vector" if self.laws.vector is not None else "bm25",
                "exact_citations": exact}

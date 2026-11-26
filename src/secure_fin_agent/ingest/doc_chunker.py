"""[내부망] 런북·장애 보고서(마크다운 Document)를 섹션(## 제목) 단위 청크로 나눈다.

섹션마다 문서 제목을 앞에 붙인다. "조치" 같은 섹션만 떼어 놓으면 어느 문서인지 알 수 없기 때문이다.
"""
from __future__ import annotations

import re

from secure_fin_agent.schema import Chunk, Document

_HEADING = re.compile(r"^##\s+(.+)$", re.MULTILINE)


def chunk_markdown(doc: Document) -> list[Chunk]:
    text = doc.text
    marks = list(_HEADING.finditer(text))
    sections = [("개요", text[:marks[0].start()] if marks else text)]
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        sections.append((m.group(1).strip(), text[m.end():end]))
    chunks = []
    for n, (heading, body) in enumerate(sections):
        if not body.strip() or (heading == "개요" and len(body.strip().splitlines()) <= 1):
            continue
        chunks.append(Chunk(chunk_id=f"{doc.doc_id}#{n}", doc_id=doc.doc_id, kind="doc",
                            title=f"{doc.title} > {heading}",
                            text=f"{doc.title} > {heading}\n{body.strip()}"))
    return chunks

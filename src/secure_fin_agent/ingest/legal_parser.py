"""[내부망] 법령 조문 구조 파서: 조 · 항 · 호 · 목. (Day 4)

예외 케이스: 제N조의M, "삭제" 조문, 항 없이 호만 있는 조, 부칙.
"""
from __future__ import annotations

import re

from secure_fin_agent.schema import Chunk, Document

# 제55조, 제55조의2 + (제목)
ARTICLE_RE = re.compile(r"^제(?P<num>\d+)조(?:의(?P<sub>\d+))?\s*(?:\((?P<title>[^)]*)\))?")
# ① ~ ⑳
PARAGRAPH_RE = re.compile(r"^(?P<mark>[①-⑳])")
# 1. 2. ...
ITEM_RE = re.compile(r"^(?P<num>\d+)\.\s")
# 가. 나. ...
SUBITEM_RE = re.compile(r"^(?P<mark>[가-하])\.\s")
# 본문 속 참조: "제23조제1항에 따라", "같은 법 제5조"
REFERENCE_RE = re.compile(r"제\d+조(?:의\d+)?(?:제\d+항)?(?:제\d+호)?")


def extract_references(text: str) -> list[str]:
    """본문에서 다른 조항 참조를 순서대로, 중복 없이 뽑는다."""
    return list(dict.fromkeys(REFERENCE_RE.findall(text)))


def parse_law(doc: Document) -> list[Chunk]:
    """법령 Document를 항 단위 Chunk 목록으로 분해한다. 짧은 조는 조 단위로 묶는다."""
    raise NotImplementedError("Day 4")

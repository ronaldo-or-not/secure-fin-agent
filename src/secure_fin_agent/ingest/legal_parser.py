"""[내부망] 법령 조문 구조 파서: 조 · 항 · 호 · 목. (Day 5)

예외 케이스: 제N조의M, "삭제" 조문, 항 없이 호만 있는 조, 부칙.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

from secure_fin_agent.schema import Chunk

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


def _article_label(num: str, sub: str | None) -> str:
    return f"제{num}조" + (f"의{sub}" if sub else "")


def _date(yyyymmdd: str | None) -> date | None:
    v = (yyyymmdd or "").strip()
    return date(int(v[:4]), int(v[4:6]), int(v[6:8])) if len(v) == 8 and v.isdigit() else None


def parse_law_xml(path: Path, law_name: str) -> list[Chunk]:
    """국가법령정보센터 XML(법령 lawService 또는 행정규칙 AdmRulService)을 조 단위 Chunk로 나눈다.

    - 법령: <조문단위>에서 조문여부가 '조문'인 것만 (장·절 제목인 '전문'은 제외). 본문 = 조문내용 + 항·호·목 내용
    - 행정규칙: <조문내용> 텍스트마다 맨 앞의 "제N조(의M)(제목)"으로 조를 식별. 장 제목 등은 제외
    정규식으로 본문 텍스트를 쪼개지 않고 XML 구조를 그대로 쓴다 (항 번호 ①과 본문 속 "①" 인용을 혼동하지 않도록).
    """
    root = ET.parse(path).getroot()
    chunks: list[Chunk] = []

    def add(article: str, title: str, text: str, effective: date | None) -> None:
        cid = f"{law_name} {article}"
        if any(c.chunk_id == cid for c in chunks):  # 같은 조 번호가 두 번 나오면(부칙 등) 앞의 것만
            return
        chunks.append(Chunk(chunk_id=cid, doc_id=law_name, kind="law", title=f"{law_name} {article}({title})",
                            text=text.strip(), law_name=law_name, article=article, effective_date=effective,
                            references=[r for r in extract_references(text) if not r.startswith(article)]))

    units = list(root.iter("조문단위"))
    if units:
        for u in units:
            if (u.findtext("조문여부") or "").strip() != "조문":
                continue
            article = _article_label(u.findtext("조문번호").strip(), (u.findtext("조문가지번호") or "").strip() or None)
            body = [u.findtext("조문내용") or ""]
            for el in u.iter():
                if el.tag in ("항내용", "호내용", "목내용") and el.text:
                    body.append(el.text.strip())
            add(article, (u.findtext("조문제목") or "").strip(), "\n".join(body), _date(u.findtext("조문시행일자")))
        return chunks

    effective = _date(root.findtext(".//시행일자"))
    for el in root.iter("조문내용"):
        text = (el.text or "").strip()
        m = ARTICLE_RE.match(text)
        if m:
            add(_article_label(m["num"], m["sub"]), m["title"] or "", text, effective)
    return chunks

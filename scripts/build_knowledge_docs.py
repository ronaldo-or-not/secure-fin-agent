"""지식베이스 마크다운 원본 일부를 DOCX·PDF·XLSX·PPTX·PNG로 변환한다 (형식별 로더 검증용).

    uv run python scripts/build_knowledge_docs.py     (또는 make knowledge-docs)

원본은 knowledge/ 아래 마크다운이고, 결과는 knowledge/generated/ 에 쓴다.
PNG의 한글 글꼴은 macOS 기본 글꼴(AppleSDGothicNeo)을 쓴다. 결과물은 커밋해서 서버에서는 글꼴 없이 쓴다.
"""
from __future__ import annotations

import re
from pathlib import Path

import openpyxl
import pymupdf
import yaml
from docx import Document as Docx
from PIL import Image, ImageDraw, ImageFont
from pptx import Presentation

ROOT = Path(__file__).resolve().parents[1] / "knowledge"
OUT = ROOT / "generated"
FONT = "/System/Library/Fonts/AppleSDGothicNeo.ttc"


def split_front_matter(path: Path) -> tuple[dict, list[str]]:
    text = path.read_text(encoding="utf-8")
    if text.startswith("---\n"):
        _, fm, body = text.split("---\n", 2)
        return yaml.safe_load(fm), body.strip().splitlines()
    return {}, text.strip().splitlines()


def table_rows(lines: list[str]) -> list[list[str]]:
    rows = [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in lines if ln.strip().startswith("|")]
    return [r for r in rows if not all(re.fullmatch(r":?-+:?", c) for c in r)]


def plain(s: str) -> str:
    return re.sub(r"\*\*|`", "", s)


def to_docx(src: Path, dst: Path) -> None:
    meta, lines = split_front_matter(src)
    doc = Docx()
    doc.core_properties.title = meta.get("title", "")
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("|"):
            block = []
            while i < len(lines) and lines[i].startswith("|"):
                block.append(lines[i])
                i += 1
            rows = table_rows(block)
            table = doc.add_table(rows=len(rows), cols=len(rows[0]))
            for r, row in enumerate(rows):
                for c, cell in enumerate(row):
                    table.cell(r, c).text = plain(cell)
            continue
        if ln.startswith("# "):
            doc.add_heading(plain(ln[2:]), level=1)
        elif ln.startswith("### "):
            doc.add_heading(plain(ln[4:]), level=3)
        elif ln.startswith("## "):
            doc.add_heading(plain(ln[3:]), level=2)
        elif ln.startswith("- "):
            doc.add_paragraph(plain(ln[2:]), style="List Bullet")
        elif ln.strip():
            doc.add_paragraph(plain(ln))
        i += 1
    doc.save(dst)


def to_pdf(src: Path, dst: Path) -> None:
    meta, lines = split_front_matter(src)
    doc = pymupdf.open()
    doc.set_metadata({"title": meta.get("title", "")})
    page, y = doc.new_page(), 60
    for ln in lines:
        text = plain(ln.lstrip("#").strip()) if ln.startswith("#") else plain(ln)
        size = 15 if ln.startswith("# ") else 12 if ln.startswith("#") else 10
        # 한 줄이 길면 폭에 맞춰 나눈다 (한글 기준 대략 글자 수로 자름)
        width = 52 if size == 10 else 40
        chunks = [text[k:k + width] for k in range(0, max(len(text), 1), width)] or [""]
        for chunk in chunks:
            if y > 800:
                page, y = doc.new_page(), 60
            page.insert_text((50, y), chunk, fontname="korea", fontsize=size)
            y += size + 6
    doc.save(dst)


def to_xlsx(src: Path, dst: Path) -> None:
    meta, lines = split_front_matter(src)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "등급 기준"
    for row in table_rows(lines):
        ws.append([plain(c) for c in row])
    rules = wb.create_sheet("상향 규칙")
    rules.append(["규칙"])
    in_rules = False
    for ln in lines:
        if ln.startswith("## "):
            in_rules = "상향" in ln
        elif in_rules and ln.startswith("- "):
            rules.append([plain(ln[2:])])
    wb.properties.title = meta.get("title", "")
    wb.save(dst)


def to_pptx(src: Path, dst: Path) -> None:
    meta, lines = split_front_matter(src)
    prs = Presentation()
    prs.core_properties.title = meta.get("title", "")
    slide = None
    for ln in lines:
        if ln.startswith("## 슬라이드:"):
            slide = prs.slides.add_slide(prs.slide_layouts[1])
            slide.shapes.title.text = ln.split(":", 1)[1].strip()
            body = slide.placeholders[1].text_frame
            body.clear()
            first = True
        elif slide is not None and ln.startswith("- "):
            para = body.paragraphs[0] if first else body.add_paragraph()
            para.text = plain(ln[2:])
            first = False
        elif slide is not None and ln.startswith("> 노트:"):
            slide.notes_slide.notes_text_frame.text = ln.split(":", 1)[1].strip()
    prs.save(dst)


def to_png(dst: Path) -> None:
    """환율 데이터 흐름도. OCR 검증용으로 한글과 영문 라벨을 함께 넣는다."""
    img = Image.new("RGB", (1200, 420), "white")
    d = ImageDraw.Draw(img)
    title_font = ImageFont.truetype(FONT, 34)
    font = ImageFont.truetype(FONT, 26)
    d.text((40, 25), "환율 데이터 흐름 (RB-03 부록)", fill="black", font=title_font)
    boxes = [("수집망", "FRED DEXKOUS"), ("반출 번들", "SHA-256 manifest"), ("내부망 반입", "hash verify"),
             ("fin-service", "median rate")]
    for k, (ko, en) in enumerate(boxes):
        x = 40 + k * 290
        d.rectangle([x, 120, x + 240, 280], outline="black", width=3)
        d.text((x + 20, 150), ko, fill="black", font=font)
        d.text((x + 20, 210), en, fill="black", font=font)
        if k < len(boxes) - 1:
            d.line([x + 240, 200, x + 290, 200], fill="black", width=3)
    d.text((40, 330), "유효 출처 2곳 미만이면 송금 차단 / min sources 2", fill="black", font=font)
    img.save(dst)


def main() -> None:
    OUT.mkdir(exist_ok=True)
    rb = ROOT / "runbooks"
    to_docx(rb / "RB-02-transfer-complaints.md", OUT / "RB-02-transfer-complaints.docx")
    to_pdf(rb / "RB-03-fx-data-anomaly.md", OUT / "RB-03-fx-data-anomaly.pdf")
    to_xlsx(rb / "severity-matrix.md", OUT / "RB-00-severity-matrix.xlsx")
    to_pptx(rb / "architecture-overview.md", OUT / "RB-06-architecture-overview.pptx")
    to_png(OUT / "RB-03-fx-data-flow.png")
    for p in sorted(OUT.iterdir()):
        print(f"생성: {p.relative_to(ROOT.parent)} ({p.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()

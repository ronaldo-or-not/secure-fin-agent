"""[내부망] 형식별 문서 로더. 어떤 형식이든 schema.Document 하나로 돌려준다.

| 형식 | 텍스트 | 표 |
|---|---|---|
| .md   | 본문 (앞부분 YAML 메타데이터는 metadata로) | 마크다운 표 |
| .pdf  | 페이지별 텍스트. 글자가 없는 페이지(스캔본)는 OCR | - |
| .docx | 문단 | 표 |
| .xlsx | 시트별 행을 탭으로 이어 붙인 텍스트 | 시트별 표 (값은 문자열로, 숫자를 뭉개지 않음) |
| .pptx | 슬라이드 제목·본문 + 발표자 노트 | - |
| .png/.jpg | OCR | - |

OCR은 Tesseract를 쓰고 모두 오프라인으로 동작한다. 한국어 학습 데이터(kor)가 없으면 영어로만 읽고
metadata["ocr_lang"]에 실제로 쓴 언어를 남긴다 (조용히 품질이 떨어지지 않도록 기록).
"""
from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import yaml

from secure_fin_agent.schema import Document, SourceType

PREFERRED_OCR_LANG = "kor+eng"


def _doc_id(path: Path) -> str:
    return path.stem


def _source_type(path: Path, meta: dict) -> SourceType:
    doc_id = str(meta.get("id", path.stem))
    if doc_id.startswith("PM-"):
        return SourceType.POSTMORTEM
    if doc_id.startswith("RB-"):
        return SourceType.RUNBOOK
    return SourceType.UPLOAD


def _md_tables(lines: list[str]) -> list[list[list[str]]]:
    tables, block = [], []
    for ln in [*lines, ""]:
        if ln.strip().startswith("|"):
            block.append([c.strip() for c in ln.strip().strip("|").split("|")])
        elif block:
            tables.append([r for r in block if not all(re.fullmatch(r":?-+:?", c) for c in r)])
            block = []
    return tables


def ocr_lang() -> str:
    """사용 가능한 OCR 언어. kor 데이터가 없으면 eng."""
    import pytesseract

    try:
        langs = set(pytesseract.get_languages(config=""))
    except pytesseract.TesseractNotFoundError as e:
        raise RuntimeError("Tesseract가 설치되어 있지 않음 (brew install tesseract)") from e
    return PREFERRED_OCR_LANG if "kor" in langs else "eng"


# Tesseract 페이지 분할 모드: 3 = 문단이 있는 일반 문서(기본), 11 = 도식·스크린샷처럼 흩어진 글자.
# 실험(Day 4, 환율 흐름도): 기본 3/8 단어, 2배 확대 4/8, psm 11 8/8 → 두 모드를 모두 돌려 신뢰도 높은 쪽을 쓴다.
OCR_PSM_CANDIDATES = (3, 11)


def _ocr_confidence(image, lang: str, psm: int) -> tuple[str, float]:
    import pytesseract

    data = pytesseract.image_to_data(image, lang=lang, config=f"--psm {psm}", output_type=pytesseract.Output.DICT)
    confs = [float(c) for c, w in zip(data["conf"], data["text"], strict=True) if w.strip() and float(c) >= 0]
    text = pytesseract.image_to_string(image, lang=lang, config=f"--psm {psm}")
    return text, (sum(confs) / len(confs) if confs else 0.0)


def _ocr(image) -> tuple[str, str, dict]:
    """OCR 결과 텍스트, 사용 언어, 진단 정보(모드별 평균 신뢰도와 선택한 모드)."""
    lang = ocr_lang()
    results = {psm: _ocr_confidence(image, lang, psm) for psm in OCR_PSM_CANDIDATES}
    best = max(results, key=lambda psm: results[psm][1])
    info = {"ocr_psm": best, "ocr_confidence": {psm: round(c, 1) for psm, (_, c) in results.items()}}
    return results[best][0], lang, info


def load_markdown(path: Path) -> Document:
    text = path.read_text(encoding="utf-8")
    meta: dict = {}
    if text.startswith("---\n"):
        _, fm, text = text.split("---\n", 2)
        meta = yaml.safe_load(fm) or {}
    body = text.strip()
    title = meta.get("title") or next((ln[2:] for ln in body.splitlines() if ln.startswith("# ")), path.stem)
    return Document(doc_id=_doc_id(path), source_type=_source_type(path, meta), title=title, text=body,
                    tables=_md_tables(body.splitlines()), path=str(path), metadata={**meta, "format": "md"})


def load_pdf(path: Path) -> Document:
    import pymupdf
    from PIL import Image

    pages, ocr_pages, lang = [], [], None
    with pymupdf.open(path) as pdf:
        title = (pdf.metadata or {}).get("title") or path.stem
        for i, page in enumerate(pdf):
            text = page.get_text().strip()
            if not text:  # 스캔 페이지: 이미지로 렌더링해서 OCR
                pix = page.get_pixmap(dpi=200)
                text, lang, info = _ocr(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
                ocr_pages.append({"page": i + 1, **info})
            pages.append(text.strip())
    meta = {"format": "pdf", "pages": len(pages), "ocr_pages": ocr_pages}
    if lang:
        meta["ocr_lang"] = lang
    return Document(doc_id=_doc_id(path), source_type=_source_type(path, {}), title=title,
                    text="\n\n".join(pages), path=str(path), metadata=meta)


def load_docx(path: Path) -> Document:
    from docx import Document as Docx

    doc = Docx(str(path))
    paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
    tables = [[[cell.text.strip() for cell in row.cells] for row in t.rows] for t in doc.tables]
    title = doc.core_properties.title or (paragraphs[0] if paragraphs else path.stem)
    return Document(doc_id=_doc_id(path), source_type=_source_type(path, {}), title=title,
                    text="\n".join(paragraphs), tables=tables, path=str(path),
                    metadata={"format": "docx", "paragraphs": len(paragraphs), "table_count": len(tables)})


def load_xlsx(path: Path) -> Document:
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    tables, parts = [], []
    for ws in wb.worksheets:
        rows = [["" if v is None else str(v) for v in row] for row in ws.iter_rows(values_only=True)]
        rows = [r for r in rows if any(c.strip() for c in r)]
        tables.append(rows)
        parts.append(f"[{ws.title}]\n" + "\n".join("\t".join(r) for r in rows))
    title = wb.properties.title or path.stem
    sheets = wb.sheetnames
    wb.close()
    return Document(doc_id=_doc_id(path), source_type=_source_type(path, {}), title=title,
                    text="\n\n".join(parts), tables=tables, path=str(path),
                    metadata={"format": "xlsx", "sheets": sheets})


def load_pptx(path: Path) -> Document:
    from pptx import Presentation

    prs = Presentation(str(path))
    parts = []
    for i, slide in enumerate(prs.slides, start=1):
        texts = [sh.text_frame.text.strip() for sh in slide.shapes if sh.has_text_frame and sh.text_frame.text.strip()]
        notes = slide.notes_slide.notes_text_frame.text.strip() if slide.has_notes_slide else ""
        parts.append(f"[슬라이드 {i}]\n" + "\n".join(texts) + (f"\n[노트] {notes}" if notes else ""))
    title = prs.core_properties.title or path.stem
    return Document(doc_id=_doc_id(path), source_type=_source_type(path, {}), title=title,
                    text="\n\n".join(parts), path=str(path), metadata={"format": "pptx", "slides": len(parts)})


def load_image(path: Path) -> Document:
    from PIL import Image

    with Image.open(path) as img:
        text, lang, info = _ocr(img.convert("RGB"))
    return Document(doc_id=_doc_id(path), source_type=_source_type(path, {}), title=path.stem,
                    text=text.strip(), path=str(path),
                    metadata={"format": path.suffix.lstrip("."), "ocr_lang": lang, **info})


LOADERS: dict[str, Callable[[Path], Document]] = {
    ".md": load_markdown,
    ".pdf": load_pdf,
    ".docx": load_docx,
    ".xlsx": load_xlsx,
    ".pptx": load_pptx,
    ".png": load_image,
    ".jpg": load_image,
    ".jpeg": load_image,
}


def load(path: Path) -> Document:
    path = Path(path)
    try:
        loader = LOADERS[path.suffix.lower()]
    except KeyError:
        raise ValueError(f"지원하지 않는 형식: {path.suffix}") from None
    return loader(path)


def load_dir(root: Path) -> list[Document]:
    """폴더 아래 지원 형식 파일을 모두 읽는다 (README 제외)."""
    return [load(p) for p in sorted(Path(root).rglob("*"))
            if p.is_file() and p.suffix.lower() in LOADERS and p.name != "README.md"]

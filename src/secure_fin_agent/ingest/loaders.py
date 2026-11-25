"""[내부망] 형식별 문서 로더. 모든 로더는 schema.Document를 돌려준다. (Day 3)

PDF: PyMuPDF 텍스트·표, 텍스트 없는 스캔 페이지는 OCR로
DOCX: 문단 + 표 / XLSX: 시트별 표를 행 단위로 / PPTX: 슬라이드 텍스트 + 노트
이미지: Tesseract kor+eng OCR (오프라인)
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from secure_fin_agent.schema import Document


def load_pdf(path: Path) -> Document:
    raise NotImplementedError("Day 3")


def load_docx(path: Path) -> Document:
    raise NotImplementedError("Day 3")


def load_xlsx(path: Path) -> Document:
    raise NotImplementedError("Day 3")


def load_pptx(path: Path) -> Document:
    raise NotImplementedError("Day 3")


def load_image(path: Path) -> Document:
    raise NotImplementedError("Day 3")


LOADERS: dict[str, Callable[[Path], Document]] = {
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

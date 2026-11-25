"""형식별 로더 테스트. 픽스처는 knowledge/generated/ (make knowledge-docs 로 생성, 커밋됨)."""
import shutil

import pymupdf
import pytest
from PIL import Image

from secure_fin_agent.config import PROJECT_ROOT
from secure_fin_agent.ingest.loaders import load, load_dir, ocr_lang
from secure_fin_agent.schema import SourceType

KB = PROJECT_ROOT / "knowledge"
GEN = KB / "generated"
needs_tesseract = pytest.mark.skipif(shutil.which("tesseract") is None, reason="Tesseract 미설치")


def test_markdown_front_matter_and_tables():
    doc = load(KB / "runbooks" / "RB-02-transfer-complaints.md")
    assert (doc.metadata["id"], doc.source_type) == ("RB-02", SourceType.RUNBOOK)
    assert doc.title == "이체 한도·수수료 민원 대응"
    assert ["1회 이체 한도", "5,000,000원 (한도 금액과 같으면 허용)"] in doc.tables[0]


def test_postmortem_source_type():
    assert load(KB / "incidents" / "PM-2025-06-overseas-double-fee.md").source_type == SourceType.POSTMORTEM


def test_docx_paragraphs_and_tables():
    doc = load(GEN / "RB-02-transfer-complaints.docx")
    assert doc.title == "이체 한도·수수료 민원 대응"
    assert "민원 유형별 확인 순서" in doc.text
    assert doc.tables[0][0] == ["항목", "값"]
    assert ["1일 이체 한도", "10,000,000원, 국내 이체와 해외송금 합산"] in doc.tables[0]


def test_pdf_text_extraction_korean():
    doc = load(GEN / "RB-03-fx-data-anomaly.pdf")
    assert doc.title == "환율 데이터 이상 대응"
    assert "유효한 출처가 2곳 미만이면" in doc.text.replace("\n", "")
    assert doc.metadata["ocr_pages"] == []


def test_xlsx_sheets_keep_cells():
    doc = load(GEN / "RB-00-severity-matrix.xlsx")
    assert doc.metadata["sheets"] == ["등급 기준", "상향 규칙"]
    assert doc.tables[0][0][:2] == ["등급", "기준"]
    assert [r[0] for r in doc.tables[0][1:]] == ["critical", "high", "medium", "low"]
    assert "1,000만 원" in doc.text


def test_pptx_slides_and_notes():
    doc = load(GEN / "RB-06-architecture-overview.pptx")
    assert doc.metadata["slides"] == 3
    assert "[슬라이드 2]" in doc.text and "요청 처리 흐름" in doc.text
    assert "[노트] 시간대가 다른 환경에서도 테스트가 통과해야 한다." in doc.text


@needs_tesseract
def test_image_ocr_records_language():
    doc = load(GEN / "RB-03-fx-data-flow.png")
    assert doc.metadata["ocr_lang"] == ocr_lang()
    for token in ("fin-service", "manifest", "median"):
        assert token in doc.text
    assert doc.metadata["ocr_psm"] in (3, 11)
    if "kor" in doc.metadata["ocr_lang"]:
        # 영어 학습 데이터만 있으면 한글은 깨진다 (확인됨: "환율 데이터 흐름" → "stS G|O|E] S=")
        for token in ("환율", "수집망", "FRED"):
            assert token in doc.text


@needs_tesseract
def test_scanned_pdf_falls_back_to_ocr(tmp_path):
    # 글자 레이어가 없는 PDF(스캔본)를 만들어 OCR 경로를 검사한다
    img_path = GEN / "RB-03-fx-data-flow.png"
    pdf = pymupdf.open()
    w, h = Image.open(img_path).size
    page = pdf.new_page(width=w, height=h)
    page.insert_image(page.rect, filename=str(img_path))
    scanned = tmp_path / "scanned.pdf"
    pdf.save(scanned)

    doc = load(scanned)
    assert [p["page"] for p in doc.metadata["ocr_pages"]] == [1]
    assert "fin-service" in doc.text


def test_unsupported_format(tmp_path):
    f = tmp_path / "a.hwp"
    f.write_text("x")
    with pytest.raises(ValueError, match="지원하지 않는 형식"):
        load(f)


def test_load_dir_reads_all_knowledge_markdown():
    docs = load_dir(KB / "runbooks") + load_dir(KB / "incidents")
    ids = {d.metadata["id"] for d in docs}
    assert {"RB-00", "RB-01", "RB-05", "RB-06", "PM-2025-03", "PM-2026-04"} <= ids
    assert len(docs) == 13

"""Day 5: 청킹·BM25·벡터·하이브리드 검색 테스트. 임베딩 모델 없이 가짜 인코더로 검증한다."""
from pathlib import Path

import numpy as np
import pytest

from secure_fin_agent.config import PROJECT_ROOT
from secure_fin_agent.eval.incidents import SERVICE_ROOT, load_scenarios
from secure_fin_agent.ingest.code_chunker import chunk_id_for, chunk_package, chunk_python_file
from secure_fin_agent.ingest.doc_chunker import chunk_markdown
from secure_fin_agent.ingest.legal_parser import parse_law_xml
from secure_fin_agent.ingest.loaders import load
from secure_fin_agent.retrieval.bm25 import BM25Index, tokenize
from secure_fin_agent.retrieval.embed import PREFIXES, VectorIndex
from secure_fin_agent.retrieval.hybrid import HybridIndex
from secure_fin_agent.schema import Chunk

LAW_DIR = PROJECT_ROOT / "data" / "raw" / "law" / "20261125"
needs_laws = pytest.mark.skipif(not LAW_DIR.exists(), reason="법령 원문 미반입 (data/는 git 제외)")


# ── 코드 청킹 ────────────────────────────────────────────────

def test_code_chunks_are_functions_methods_and_module(tmp_path):
    f = tmp_path / "m.py"
    f.write_text('"""모듈 설명"""\nX = 1\n\n\ndef f():\n    return X\n\n\nclass C:\n    y: int = 2\n\n'
                 '    def m(self):\n        return 3\n', encoding="utf-8")
    chunks = {c.chunk_id: c for c in chunk_python_file(f, "pkg/m.py")}
    assert set(chunks) == {"pkg/m.py::f", "pkg/m.py::C.m", "pkg/m.py::C", "pkg/m.py::<module>"}
    assert "return 3" in chunks["pkg/m.py::C.m"].text and "y: int = 2" in chunks["pkg/m.py::C"].text
    assert "모듈 설명" in chunks["pkg/m.py::<module>"].text and "X = 1" in chunks["pkg/m.py::<module>"].text
    assert chunks["pkg/m.py::f"].text.startswith("# pkg/m.py :: f")  # 위치 이름을 본문 앞에 붙임


def test_decorators_stay_with_function(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("import functools\n\n\n@functools.cache\ndef g():\n    return 1\n", encoding="utf-8")
    assert "@functools.cache" in {c.chunk_id: c for c in chunk_python_file(f, "m.py")}["m.py::g"].text


def test_every_scenario_root_cause_maps_to_a_chunk():
    chunks = chunk_package(SERVICE_ROOT)
    for sid, sc in load_scenarios().items():
        cid = chunk_id_for(sc["root_cause"]["file"], sc["root_cause"]["function"], chunks)
        assert cid.startswith(sc["root_cause"]["file"]), sid
    # 함수가 아닌 원인(타입 별칭 Won)은 모듈 청크로 간다
    assert chunk_id_for("fin_service/main.py", "Won", chunks) == "fin_service/main.py::<module>"


def test_unknown_location_raises():
    with pytest.raises(KeyError):
        chunk_id_for("fin_service/없는파일.py", "f", chunk_package(SERVICE_ROOT))


# ── 문서·법령 청킹 ────────────────────────────────────────────

def test_markdown_sections_carry_document_title():
    doc = load(PROJECT_ROOT / "knowledge" / "runbooks" / "RB-02-transfer-complaints.md")
    chunks = chunk_markdown(doc)
    assert len(chunks) >= 3 and all(c.text.startswith("이체 한도·수수료 민원 대응 > ") for c in chunks)
    assert len({c.chunk_id for c in chunks}) == len(chunks)


@needs_laws
def test_law_articles_from_xml():
    chunks = {c.chunk_id: c for c in parse_law_xml(LAW_DIR / "국고금_관리법.xml", "국고금 관리법")}
    c = chunks["국고금 관리법 제47조"]
    assert (c.article, str(c.effective_date)) == ("제47조", "2026-01-02")
    assert "10원 미만의 끝수" in c.text and "준용할 수 있다" in c.text  # 항이 모두 들어감


@needs_laws
def test_branch_articles_and_admin_rules():
    law = {c.chunk_id for c in parse_law_xml(LAW_DIR / "소득세법_시행령.xml", "소득세법 시행령")}
    assert "소득세법 시행령 제149조의3" in law
    rule = {c.chunk_id: c for c in parse_law_xml(LAW_DIR / "전자금융감독규정시행세칙.xml", "전자금융감독규정시행세칙")}
    assert "제3자의 검증" in rule["전자금융감독규정시행세칙 제2조의7"].text


# ── BM25 ──────────────────────────────────────────────────

def test_tokenizer_splits_identifiers_and_keeps_articles():
    toks = tokenize("free_interbank_per_month FxRates 소득세법 제 149 조의 3 한도가")
    assert {"interbank", "free_interbank_per_month", "fx", "rates", "제149조의3", "한도"} <= set(toks)
    assert "가" not in toks  # 조사 제외


def _chunks(texts: dict[str, str]) -> list[Chunk]:
    return [Chunk(chunk_id=k, doc_id=k, text=v) for k, v in texts.items()]


def test_bm25_ranks_matching_chunk_first():
    idx = BM25Index(_chunks({"a": "환율 중간값 산정", "b": "이체 한도 확인", "c": "부가가치세 계산"}))
    assert idx.search("1일 이체 한도", 3)[0] == "b"


def test_bm25_rejects_empty():
    with pytest.raises(ValueError):
        BM25Index([])


# ── 벡터·하이브리드 (가짜 인코더) ──────────────────────────────

class FakeEncoder:
    """글자 종류별 개수로 만든 벡터. 접두어가 붙었는지 기록한다."""

    def __init__(self):
        self.seen: list[str] = []

    def __call__(self, texts):
        self.seen += texts
        return np.array([[t.count(ch) for ch in "환율이체한도세"] for t in texts], dtype=float) + 1e-3


def test_e5_prefixes_are_applied():
    enc = FakeEncoder()
    VectorIndex(_chunks({"a": "환율"}), enc, "intfloat/multilingual-e5-large").search("환율", 1)
    assert enc.seen == ["passage: 환율", "query: 환율"]


def test_bge_has_no_prefix_and_unknown_model_rejected():
    enc = FakeEncoder()
    VectorIndex(_chunks({"a": "환율"}), enc, "BAAI/bge-m3").search("환율", 1)
    assert enc.seen == ["환율", "환율"]
    with pytest.raises(ValueError, match="접두어"):
        VectorIndex(_chunks({"a": "x"}), enc, "some/unknown-model")
    assert set(PREFIXES) == {"BAAI/bge-m3", "nlpai-lab/KURE-v1", "intfloat/multilingual-e5-large"}
    from secure_fin_agent.retrieval.embed import REVISIONS, WEIGHT_FILES
    assert set(REVISIONS) == set(WEIGHT_FILES) == set(PREFIXES)  # 모델마다 접두어·커밋·파일이 모두 정해져 있어야 함


def test_vector_search_orders_by_cosine():
    idx = VectorIndex(_chunks({"fx": "환율 환율", "tr": "이체 한도", "tax": "세세"}), FakeEncoder(), "BAAI/bge-m3")
    assert idx.search("환율", 3)[0] == "fx"


def test_hybrid_combines_both():
    chunks = _chunks({"a": "환율 중간값", "b": "이체 한도", "c": "세금"})
    hyb = HybridIndex(BM25Index(chunks), VectorIndex(chunks, FakeEncoder(), "BAAI/bge-m3"))
    assert hyb.search("이체 한도", 2)[0] == "b"


# ── Day 5 검토 반영 ───────────────────────────────────────────

FIX = Path(__file__).parent / "fixtures"


def test_law_parser_on_fixture_without_data_dir():
    # data/raw는 git에 없으므로 작은 XML 픽스처로 파서를 항상 검사한다
    chunks = {c.chunk_id: c for c in parse_law_xml(FIX / "law_sample.xml", "예시법")}
    assert set(chunks) == {"예시법 제1조", "예시법 제46조", "예시법 제46조의2"}  # 장 제목·삭제 조문·부칙 제외
    c = chunks["예시법 제46조"]
    assert c.text.startswith("예시법 제46조(본조)") and "첫째 호" in c.text  # 법령 이름을 본문 앞에 붙임
    assert c.references == ["제46조의2", "제10조제1항"]  # 자기 조의 가지조 참조를 잃지 않음
    assert str(chunks["예시법 제46조의2"].effective_date) == "2026-10-01"


def test_admin_rule_fixture():
    chunks = {c.chunk_id: c for c in parse_law_xml(FIX / "admrul_sample.xml", "예시세칙")}
    assert set(chunks) == {"예시세칙 제2조의7"} and "제3자의 검증" in chunks["예시세칙 제2조의7"].text


def test_bm25_returns_only_matching_chunks():
    # 점수 0 청크를 이름 순서로 채워 돌려주면 RRF에서 그 순서가 점수가 된다 (검토에서 지적)
    idx = BM25Index(_chunks({"a_first": "환율", "b": "이체 한도", "z_last": "세금"}))
    assert idx.search("이체 한도", 10) == ["b"]
    assert idx.search("", 10) == []


def test_chunk_id_for_rejects_typos(tmp_path):
    chunks = chunk_package(SERVICE_ROOT)
    with pytest.raises(KeyError):
        chunk_id_for("fin_service/transfer.py", "TransferService.intrbank_fee", chunks)  # 오타가 모듈 청크로 새지 않음
    assert chunk_id_for("fin_service/tax.py", "VAT_RATE", chunks) == "fin_service/tax.py::<module>"


def test_property_setter_merged_and_class_header_complete(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("from dataclasses import dataclass\n\n\n@dataclass\nclass A(\n    object,\n):\n    x: int = 1\n\n"
                 "    @property\n    def v(self):\n        return 1\n\n    @v.setter\n    def v(self, val):\n        pass\n",
                 encoding="utf-8")
    chunks = chunk_python_file(f, "m.py")
    ids = [c.chunk_id for c in chunks]
    assert len(ids) == len(set(ids))
    by = {c.chunk_id: c.text for c in chunks}
    assert "@v.setter" in by["m.py::A.v"] and "@property" in by["m.py::A.v"]
    assert "@dataclass" in by["m.py::A"] and "object," in by["m.py::A"]

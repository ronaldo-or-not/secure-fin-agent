from secure_fin_agent.eval.metrics import recall_at_k, reciprocal_rank
from secure_fin_agent.ingest.legal_parser import ARTICLE_RE, extract_references
from secure_fin_agent.retrieval.hybrid import rrf_fuse


def test_rrf_rewards_agreement():
    bm25 = ["a", "b", "c"]
    vector = ["b", "d", "a"]
    fused = [doc for doc, _ in rrf_fuse([bm25, vector])]
    assert fused[:2] == ["b", "a"]  # 두 검색기 모두 찾은 문서가 위로
    assert set(fused) == {"a", "b", "c", "d"}


def test_rrf_top_n_and_duplicates():
    fused = rrf_fuse([["a", "a", "b"]], top_n=1)
    assert fused == [("a", 1 / 61)]


def test_metrics():
    assert recall_at_k(["x", "a", "y", "b"], ["a", "b"], k=2) == 0.5
    assert reciprocal_rank(["x", "y", "a"], ["a"]) == 1 / 3
    assert reciprocal_rank(["x"], ["a"]) == 0.0


def test_article_regex():
    m = ARTICLE_RE.match("제55조의2(토지등 양도소득에 대한 과세특례)")
    assert (m["num"], m["sub"], m["title"]) == ("55", "2", "토지등 양도소득에 대한 과세특례")


def test_extract_references():
    text = "제23조제1항에 따라 신고하고, 제23조제1항 및 제5조의2를 준용한다."
    assert extract_references(text) == ["제23조제1항", "제5조의2"]

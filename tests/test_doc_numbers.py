"""문서에 적힌 측정값이 결과 파일과 같은지 검사한다.

과거 실수: 속도 1.7배(실제 1.1배), 뮤테이션 68.5%(실제 68.2%)처럼 손으로 옮기면서 숫자가 틀어졌다.
그래서 측정 결과표는 스크립트가 결과 파일에서 생성하고, 이 테스트가 대조한다.
"""
import pytest

from secure_fin_agent.eval import retrieval_bench as rb


@pytest.mark.skipif(not rb.OUT_DIR.exists(), reason="검색 결과 파일 없음")
def test_embedding_benchmark_table_matches_results():
    text = rb.DOC.read_text(encoding="utf-8")
    table = text[text.index(rb.BEGIN) + len(rb.BEGIN):text.index(rb.END)].strip()
    assert table == rb.render_markdown(rb.load_results()), "표를 손으로 고쳤거나 결과가 바뀜 → retrieval_bench report"


def test_results_record_provenance():
    for r in rb.load_results():
        p = r["provenance"]
        assert {"git_commit", "git_dirty", "scenarios_sha256", "law_queries_sha256", "law_corpus_sha256",
                "versions"} <= set(p)
        assert not p["git_dirty"], f"{r['task']} {r['method']}: 미커밋 상태에서 측정한 결과"
        if r["model"]:
            assert p.get("model_revision"), "임베딩 결과에 모델 커밋이 없음"


def test_all_results_share_labels_and_corpus():
    # 방법끼리 비교하려면 같은 정답·같은 코퍼스로 측정했어야 한다
    results = rb.load_results()
    for key in ("scenarios_sha256", "law_queries_sha256", "law_corpus_sha256"):
        assert len({r["provenance"][key] for r in results}) <= 1, key

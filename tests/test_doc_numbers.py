"""문서의 측정값이 결과 파일과 같은지, 결과 파일이 스스로 맞는지 검사한다.

과거 실수: 속도 1.7배(실제 1.1배), 뮤테이션 68.5%(실제 68.2%)처럼 손으로 옮기면서 숫자가 틀어졌다.
Day 5 적대적 검토: 처음 버전은 "문서 표 = 결과 파일"만 봐서, 결과 파일의 요약을 손으로 고치면 그대로 통과했다.
그래서 요약 = 행 평균, 행 지표 = 저장된 순위, 기록된 정답 해시 = 현재 정답 파일까지 검사한다.
(이 검사도 결과 파일 전체를 일관되게 위조하는 것까지 막지는 못한다. BM25는 다시 돌려서 대조할 수 있다)
"""
import pytest

from secure_fin_agent.eval import incidents
from secure_fin_agent.eval import retrieval_bench as rb

RESULTS = rb.load_results()
needs_results = pytest.mark.skipif(not RESULTS, reason="검색 결과 파일 없음")


@needs_results
def test_embedding_benchmark_table_matches_results():
    text = rb.DOC.read_text(encoding="utf-8")
    table = text[text.index(rb.BEGIN) + len(rb.BEGIN):text.index(rb.END)].strip()
    assert table == rb.render_markdown(RESULTS), "표를 손으로 고쳤거나 결과가 바뀜 → retrieval_bench report"


@pytest.mark.parametrize("r", RESULTS, ids=lambda r: rb.result_name(r["task"], r["method"], r["model"]))
def test_result_is_internally_consistent(r):
    for row in r["rows"]:
        assert {k: row[k] for k in ("rank", "hit@1", "hit@5", "rr")} == rb.row_metrics(row["ranking"], row["gold"])
    assert r["summary"] == rb.summarize(r["rows"], r["summary"]["corpus_size"])


@pytest.mark.parametrize("r", RESULTS, ids=lambda r: rb.result_name(r["task"], r["method"], r["model"]))
def test_result_provenance_matches_current_labels(r):
    p = r["provenance"]
    assert not p["git_dirty"], "미커밋 상태에서 측정한 결과"
    assert p["label_version"] == rb.LABEL_VERSION
    assert p["scenarios_sha256"] == rb._sha256(incidents.SCENARIOS_FILE), "시나리오 정답이 측정 후 바뀜"
    assert p["law_queries_sha256"] == rb._sha256(rb.LAW_QUERIES), "법령 정답이 측정 후 바뀜"
    if rb.LAW_DIR.exists():
        assert p["law_corpus_sha256"] == rb._corpus_sha256(), "법령 코퍼스가 다름"
    if r["model"]:
        from secure_fin_agent.retrieval.embed import REVISIONS
        assert p["model_revision"] == REVISIONS[r["model"]], "실제로 읽은 모델 커밋이 고정값과 다름"


@needs_results
def test_code_gold_matches_fresh_injection_diff():
    # 코드 정답(v2)은 버그 주입 diff로 기계적으로 만든다. 결과 파일의 정답이 지금 다시 만든 정답과 같아야 한다
    fresh = {c["id"]: c["gold"] for c in rb.code_cases()}
    for r in (r for r in RESULTS if r["task"] == "code"):
        assert {row["id"]: row["gold"] for row in r["rows"]} == fresh


def test_baseline_doc_table_matches_runs():
    from secure_fin_agent.eval import baseline
    runs = baseline.load_runs()
    if not [r for r in runs if r["complete"]]:
        pytest.skip("기준선 결과 없음")
    text = baseline.DOC.read_text(encoding="utf-8")
    table = text[text.index(baseline.BEGIN) + len(baseline.BEGIN):text.index(baseline.END)].strip()
    assert table == baseline.render_markdown(runs), "기준선 표를 손으로 고쳤거나 결과가 바뀜 → baseline report"

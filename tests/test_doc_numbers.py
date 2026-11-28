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


# ── 방어 코드 뮤테이션 결과 (Day 10 늦은 검토) ─────────────────────
from secure_fin_agent.eval import mutation_guards as mg

GUARDS = __import__("json").loads(mg.RESULT_FILE.read_text(encoding="utf-8")) if mg.RESULT_FILE.exists() else None
needs_guards = pytest.mark.skipif(GUARDS is None, reason="방어 코드 뮤테이션 결과 없음")
GUARD_RUNS = {run: __import__("json").loads(path.read_text(encoding="utf-8"))
              for run, (path, _, _) in mg.RUNS.items() if path.exists()}


@pytest.mark.parametrize("run", sorted(GUARD_RUNS))
def test_guard_mutation_table_matches_results(run):
    _, begin, end = mg.RUNS[run]
    text = mg.DOC.read_text(encoding="utf-8")
    table = text[text.index(begin) + len(begin):text.index(end)].strip()
    assert table == mg.render_markdown(GUARD_RUNS[run]), "표를 손으로 고쳤거나 결과가 바뀜 → mutation_guards report"


@pytest.mark.parametrize("run", sorted(GUARD_RUNS))
def test_guard_mutation_results_match_current_code_and_are_consistent(run):
    g = GUARD_RUNS[run]
    for src, sha in g["sources_sha256"].items():
        assert mg._sha256(mg.PROJECT_ROOT / src) == sha, f"{src}가 측정 후 바뀜 → 다시 측정"
    assert set(g["survivors"]) == {n for n, s in g["statuses"].items() if s == "survived"}
    assert "not checked" not in g["statuses"].values()
    for s in g["survivors"].values():
        assert s["string_only"] == mg.string_only(s["minus"], s["plus"])
    # 전체 실행 뒤 다시 돌린 변형: 기준에서 생존이었어야 한다
    if fu := g.get("followup"):
        assert set(fu["rerun_killed"]) | set(fu["rerun_survived"]) <= set(g["survivors"])
        assert not set(fu["rerun_killed"]) & set(fu["rerun_survived"])
        # tests_sha256는 기록 당시 값(정보용). 테스트는 계속 늘어나므로 지금 파일과의 일치는 강제하지 않는다
        assert set(fu["tests_sha256"]) == set(mg.TESTS + mg.COPIED_HELPERS)


VERDICTS = (__import__("yaml").safe_load(mg.VERDICT_FILE.read_text(encoding="utf-8"))
            if mg.VERDICT_FILE.exists() else None)


@pytest.mark.skipif(VERDICTS is None, reason="판정 기록 없음")
def test_every_survivor_has_a_checkable_verdict():
    # 변형마다의 판정: 생존 변형과 정확히 같은 집합, 허용된 판정, 규칙이 붙은 이유는 저장된 diff에서 양방향으로 다시 확인
    survivors = GUARD_RUNS[VERDICTS["run"]]["survivors"]
    reasons, mutants = VERDICTS["reasons"], VERDICTS["mutants"]
    assert set(mutants) == set(survivors), "생존 변형과 판정 목록이 다름 → verdicts.yaml 갱신"
    assert set(mutants.values()) <= set(reasons), "정의되지 않은 이유 코드"
    assert set(reasons) <= set(mutants.values()), "쓰이지 않는 이유 코드"
    for code, r in reasons.items():
        assert r["verdict"] in mg.VERDICTS and r["text"].strip(), code
        assert r.get("rule") in (None, *mg.VERDICT_RULES), code
    for name, s in survivors.items():
        first = next((rule for rule, f in mg.VERDICT_RULES.items() if f(s)), None)
        assert reasons[mutants[name]].get("rule") == first, (name, mutants[name], first)
    # 테스트를 추가해 잡힌 변형은 동작이 다르다는 뜻이므로 '동등' 판정일 수 없다
    killed = (GUARD_RUNS[VERDICTS["run"]].get("followup") or {}).get("rerun_killed", [])
    wrong = [n for n in killed if reasons[mutants[n]]["verdict"] == "equivalent"]
    assert not wrong, f"동등으로 판정했는데 테스트가 잡음 → 판정 수정: {wrong}"


def test_verdict_rules():
    upper = {"minus": 'p.read_text(encoding="utf-8")', "plus": 'p.read_text(encoding="UTF-8")'}
    assert mg.VERDICT_RULES["enc_upper"](upper) and not mg.VERDICT_RULES["enc_locale"](upper)
    for plus in ['p.write_text(t, )', 'p.write_text(t, encoding=None)']:
        assert mg.VERDICT_RULES["enc_locale"]({"minus": 'p.write_text(t, encoding="utf-8")', "plus": plus})
    assert not mg.VERDICT_RULES["enc_locale"]({"minus": 'p.write_text(t, encoding="utf-8")', "plus": 'p.write_text(None, )'})
    assert mg.VERDICT_RULES["ensure_none"]({"minus": "json.dumps(x, ensure_ascii=False)",
                                            "plus": "json.dumps(x, ensure_ascii=None)"})
    assert not mg.VERDICT_RULES["ensure_none"]({"minus": "json.dumps(x, ensure_ascii=False)",
                                                "plus": "json.dumps(x, ensure_ascii=True)"})


def test_string_only_classification():
    assert mg.string_only('log.info("a %s", x)', 'log.info("XXa %sXX", x)')
    assert not mg.string_only('if a > b:', 'if a >= b:')
    assert not mg.string_only('f(x, "a")', 'f(None, "a")')
    # f-string의 {} 안 식이 바뀌면 문구가 아니다 (독립 검토가 찾은 오분류)
    assert not mg.string_only('x = f"a {state.get(1)} b"', 'x = f"a {None} b"')
    assert mg.string_only('x = f"a {y} b"', 'x = f"XXa {y} bXX"')
    assert mg.string_only("m = d['key']", "m = d['KEY']") and not mg.string_only('s = "a"', 's = "a"')
    assert not mg.string_only('t = "가" + x', 't = "가" - x')
    assert mg.module_of("secure_fin_agent.orchestrator.store.xǁIncidentStoreǁcreate__mutmut_8") == "orchestrator/store.py"


def test_agent_eval_doc_table_matches_runs():
    from secure_fin_agent.eval import agent_eval as ae

    text = ae.DOC.read_text(encoding="utf-8")
    table = text[text.index(ae.BEGIN) + len(ae.BEGIN):text.index(ae.END)].strip()
    assert table == ae.render_markdown(ae.load_runs()), "표를 손으로 고쳤거나 결과가 바뀜 → agent_eval report"

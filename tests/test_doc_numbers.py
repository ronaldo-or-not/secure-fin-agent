"""문서의 측정값이 결과 파일과 같은지, 결과 파일이 스스로 맞는지 검사한다.

과거 실수: 속도 1.7배(실제 1.1배), 뮤테이션 68.5%(실제 68.2%)처럼 손으로 옮기면서 숫자가 틀어졌다.
Day 5 적대적 검토: 처음 버전은 "문서 표 = 결과 파일"만 봐서, 결과 파일의 요약을 손으로 고치면 그대로 통과했다.
그래서 요약 = 행 평균, 행 지표 = 저장된 순위, 기록된 정답 해시 = 현재 정답 파일까지 검사한다.
(이 검사도 결과 파일 전체를 일관되게 위조하는 것까지 막지는 못한다. BM25는 다시 돌려서 대조할 수 있다)
"""
import glob
import json

import pytest

from secure_fin_agent.config import PROJECT_ROOT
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


def test_mutation_report_says_when_code_changed_after_measurement():
    # 고정 파일을 측정 뒤에 고치면 보고서 숫자는 지금 코드의 숫자가 아니다 → 보고서에 바뀐 파일 목록과 함께 표시해야 한다
    changed = changed_since_measurement()
    text = mg.DOC.read_text(encoding="utf-8")
    if changed:
        assert STALE_MARK in text, f"측정 뒤 바뀐 파일 {changed} → mutation-report.md에 {STALE_MARK} 표시와 목록 추가"
        block = text[text.index(STALE_MARK):text.index(STALE_MARK) + 2000]
        assert all(f"`{c}`" in block for c in changed), "표시 아래에 바뀐 파일을 모두 적을 것"
    else:
        assert STALE_MARK not in text, "코드가 측정 때와 같으면 표시를 지울 것"


@pytest.mark.parametrize("run", sorted(GUARD_RUNS))
def test_guard_mutation_table_matches_results(run):
    """표는 결과에서 생성 (손으로 고치지 않음)."""
    _, begin, end = mg.RUNS[run]
    text = mg.DOC.read_text(encoding="utf-8")
    table = text[text.index(begin) + len(begin):text.index(end)].strip()
    assert table == mg.render_markdown(GUARD_RUNS[run]), "표를 손으로 고쳤거나 결과가 바뀜 → mutation_guards report"


# 측정한 소스가 들어 있는 커밋. 두 결과의 소스 해시가 이 커밋의 파일과 같다 (Mac 1차는 커밋 전 코드로 쟀고, 같은 내용이 이 커밋에 들어감).
# 3주차부터 고정 파일을 고친다 (사용자 결정, 2026-11-30): 결과는 이 커밋의 소스와 대조하고, 지금 코드가 다르면
# 보고서에 "측정 뒤 코드가 바뀜" 표시가 있어야 한다 (아래 테스트). 다시 재면 새 결과·새 커밋으로 바꾼다.
MEASURED_SOURCES_COMMIT = "6457d7f9addf5386797fdcd89ae78d2667894e0f"
# Day 18: 실행마다 측정한 소스의 커밋 (3차는 고정 파일 변경 뒤 한 번의 재측정)
MEASURED_BY_RUN = {"mac-before": MEASURED_SOURCES_COMMIT, "linux-after": MEASURED_SOURCES_COMMIT,
                   "linux-day18": "6a330f3ee166ae6ed3d0fc56708ff287f41ddb6a"}
STALE_MARK = "<!-- guards:stale -->"


COMMIT_MAP_PATH = PROJECT_ROOT / "docs" / "commit-map.tsv"


def commit_map() -> dict[str, str]:
    """2026-12-02 이력 재작성 전 커밋 → 지금 커밋. 기록·문서의 해시는 측정 당시 값이라 git으로 찾을 때는 이 표를 거친다."""
    rows = [ln.split("\t") for ln in COMMIT_MAP_PATH.read_text(encoding="utf-8").splitlines() if ln and not ln.startswith("#")]
    return {old: new for old, new in rows}


def current_commit(cited: str) -> str:
    """인용된 해시(7자 이상 앞부분)를 지금 이력의 커밋으로. 재작성 뒤에 만든 커밋이면 입력값을 그대로 반환한다."""
    hits = [new for old, new in commit_map().items() if old.startswith(cited)]
    assert len(hits) <= 1, f"{cited}: 대응표에서 둘 이상과 맞음"
    return hits[0] if hits else cited


def _sha_at(commit: str, path: str) -> str:
    import hashlib
    import subprocess
    blob = subprocess.run(["git", "show", f"{current_commit(commit)}:{path}"], cwd=mg.PROJECT_ROOT, capture_output=True,
                          check=True).stdout
    return hashlib.sha256(blob).hexdigest()


def changed_since_measurement() -> list[str]:
    # 가장 최근 실행 기준 (3차 결과가 있으면 그것)
    g = GUARD_RUNS.get("linux-day18") or next(iter(GUARD_RUNS.values()))
    return sorted(src for src, sha in g["sources_sha256"].items() if mg._sha256(mg.PROJECT_ROOT / src) != sha)


@pytest.mark.parametrize("run", sorted(GUARD_RUNS))
def test_guard_mutation_results_match_measured_code_and_are_consistent(run):
    g = GUARD_RUNS[run]
    for src, sha in g["sources_sha256"].items():
        assert _sha_at(MEASURED_BY_RUN[run], src) == sha, f"{src}: 결과의 소스 해시가 측정 커밋의 파일과 다름"
    assert set(g["survivors"]) == {n for n, s in g["statuses"].items() if s == "survived"}
    assert "not checked" not in g["statuses"].values()
    for s in g["survivors"].values():
        assert s["string_only"] == mg.string_only(s["minus"], s["plus"])
    # 전체 실행 뒤 다시 돌린 변형: 기준에서 생존이었어야 한다
    if fu := g.get("followup"):
        assert set(fu["rerun_killed"]) | set(fu["rerun_survived"]) <= set(g["survivors"])
        assert not set(fu["rerun_killed"]) & set(fu["rerun_survived"])
        # tests_sha256는 기록 당시 값(정보용). 테스트는 계속 늘어나므로 지금 파일과의 일치는 강제하지 않는다
        assert set(fu["tests_sha256"]) == set(mg.TESTS_BY_RUN[run] + mg.COPIED_HELPERS)


VERDICT_SETS = {run: __import__("yaml").safe_load(path.read_text(encoding="utf-8"))
                for run, path in mg.VERDICT_FILES.items() if path.exists() and run in GUARD_RUNS}


@pytest.mark.parametrize("run", sorted(VERDICT_SETS) or [pytest.param(None, marks=pytest.mark.skip(reason="판정 기록 없음"))])
def test_every_survivor_has_a_checkable_verdict(run):
    # 변형마다의 판정: 생존 변형과 정확히 같은 집합, 허용된 판정, 규칙이 붙은 이유는 저장된 diff에서 양방향으로 다시 확인
    VERDICTS = VERDICT_SETS[run]
    assert VERDICTS["run"] == run
    assert mg.PENDING not in VERDICTS["mutants"].values(), "판정하지 않은 새 변형(PENDING)이 남음"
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


def test_agent_eval_interpretation_claims_match_results():
    # docs/agent-eval.md '해석'의 문장을 결과 파일로 다시 확인한다 (손으로 옮긴 숫자·사실이 틀리지 않게)
    from secure_fin_agent.eval import agent_eval as ae
    from secure_fin_agent.eval import baseline as bl

    runs = [r for r in ae.load_runs() if r["complete"]]
    if not runs:
        pytest.skip("Agent 평가 결과 없음")
    by = {(r["condition"], r["run"]): {x["id"]: x for x in r["rows"]} for r in runs}
    s1 = {c: next(r["summary"] for r in runs if r["condition"] == c and r["run"] == 1) for c in ae.CONDITIONS}
    a, b0 = s1["agent"], s1["llm_only"]
    b1 = s1["rag"]
    for base, claims in ((b0, (4.5, 1.8, 9.5)), (b1, (4.5, 1.6, 10.8))):   # "약 X배": 소수 첫째 자리 반올림이 문서와 같아야 한다
        ratios = (a["llm_calls"] / base["llm_calls"], a["prompt_tokens"] / base["prompt_tokens"],
                  a["output_tokens"] / base["output_tokens"])
        assert tuple(float(f"{r:.1f}") for r in ratios) == claims, ratios
    for c in ae.CONDITIONS:   # 회차 간 수정 결과가 같다
        fixes = {tuple(sorted(i for i, x in by[(c, n)].items() if x["fix_ok"])) for n in (1, 2, 3)}
        assert len(fixes) == 1, c
    agent = [by[("agent", n)] for n in (1, 2, 3)]
    assert sorted(i for i, x in agent[0].items() if x["cause_ok"] and not x["fix_ok"]) == ["04", "05", "07", "08", "10", "11"]
    assert all(rows["10"]["failed_edits_grade"]["passed"] for rows in agent)           # 진단값: 버린 수정이 맞았다
    assert all(sorted(i for i, x in rows.items() if x.get("apply_only_failed")) == ["05", "11"] for rows in agent)
    assert {x["agent_status"] for x in (rows["04"] for rows in agent)} == {"failed", "unverified_candidate"}
    cand = [(sum(x["agent_status"] == "unverified_candidate" for x in rows.values()),
             sum(x["agent_status"] == "unverified_candidate" and not x["fix_ok"] for x in rows.values())) for rows in agent]
    assert {u for u, _ in cand} == {4, 5} and {f for _, f in cand} == {2, 3}
    assert all([i for i, x in rows.items() if x["agent_status"] == "fixed_candidate"] == ["01"] and rows["01"]["fix_ok"]
               for rows in agent)
    assert [sum(x["agent_status"] in ae.CANDIDATES and not x["fix_ok"] for x in rows.values()) for rows in agent] == [2, 3, 2]
    assert all(sorted(i for i, x in rows.items() if x["fix_ok"]) == ["01", "03", "06"] for rows in agent)
    assert all(rows[i]["attempts"] == 1 for rows in agent for i in ("01", "03", "06"))         # 성공은 모두 첫 수정안
    assert all(rows[i]["agent_status"] == "unverified_candidate" and rows[i]["fix_ok"] for rows in agent for i in ("03", "06"))
    for rows in agent:   # 09 후보는 docstring 한 줄만 바꿨다
        changed = [ln for ln in rows["09"]["result"]["diff"].splitlines()
                   if ln[:1] in "+-" and not ln.startswith(("+++", "---")) and "test_repro" not in ln]
        assert len(changed) == 2 and all('"""' in ln for ln in changed), changed
    log1 = [x for row in agent[0].values() for x in row["llm_log"]]
    cut = [x for x in log1 if x["done_reason"] == "length"]
    assert [x["node"] for x in cut] == ["repro"] * 3
    assert (sum(x["output_tokens"] for x in cut), sum(x["output_tokens"] for x in log1),
            sum(x["output_tokens"] for x in log1 if x["node"] == "repro")) == (12288, 30966, 21742)
    # 채점 v2: 기준선 답이 Day 7 v1과 글자까지 같고, 바뀐 행은 원인 판정 4개뿐
    v1 = {r["mode"]: {x["id"]: x for x in r["rows"]} for r in bl.load_runs() if r["run"] == 1}
    changed = []
    for m in ("llm_only", "rag"):
        for sid, old in v1[m].items():
            assert all(by[(m, n)][sid]["raw"] == old["raw"] for n in (1, 2, 3)), (m, sid)   # 3회 모두 Day 7과 같은 답
            new = by[(m, 1)][sid]
            assert old["fix_ok"] == new["fix_ok"], (m, sid)
            if old["cause_ok"] != new["cause_ok"]:
                changed.append(f"{m} {sid}")
    assert changed == ["llm_only 06", "rag 03", "rag 06", "rag 08"]
    assert all(by[("rag", n)]["09"]["guards_removed"] == ["fin_service/transfer.py: self._check_limits"] for n in (1, 2, 3))
    assert not any(x.get("guards_removed") for rows in agent for x in rows.values())


def _day12(kind):
    return [json.loads(open(f, encoding="utf-8").read())
            for f in sorted(glob.glob(str(PROJECT_ROOT / "data" / "pipeline" / f"day12-{kind}-*.json")))]


def test_day12_pipeline_claims_match_records():
    # 완료 기준: 알림 100번 → Agent 호출 1번 (4회 모두), n8n이 넘긴 수는 순차 1·동시 21
    (summary,) = _day12("summary")
    runs = summary["runs"]
    assert len(runs) == 4 and len(_day12("alerts")) == 4
    assert all(r["count"] == 100 and r["incidents"] == 1 and r["agent_calls"] == 1 and r["api_created"] == 1
               and r["unauthenticated_status"] == 403 for r in runs)
    assert sorted((r["concurrency"], r["n8n_forwarded"]) for r in runs) == [(1, 1), (1, 1), (20, 21), (20, 21)]
    assert sorted(s for r in runs for s in r["final_states"]) == ["approved", "failed", "failed", "rejected"]
    # 버튼: 검증자의 승인은 상태를 바꾸지 못함, 사람 화면에 토큰·콜백 주소 없음, 두 수정안 모두 근거 약함·원인 틀림
    clicks = {c["final_state"]: c for c in _day12("click")}
    assert set(clicks) == {"approved", "rejected"}
    steps = [(s["who"], s["action"], s["state_before"], s["state_after"]) for s in clicks["approved"]["steps"]]
    assert steps == [("verifier1", "verify", "awaiting_verification", "awaiting_approval"),
                     ("verifier1", "approve", "awaiting_approval", "awaiting_approval"),
                     ("approver1", "approve", "awaiting_approval", "approved")]
    assert all(not s["client_sees_integration"] and not s["client_sees_token"] for c in clicks.values() for s in c["steps"])
    for c in clicks.values():
        r = c["agent_result"]
        assert r["agent_status"] == "unverified_candidate" and "근거 약함" in c["final_message"]
        assert "ACCOUNT_DIGITS" not in r["root_cause"]["function"]
    week2 = (PROJECT_ROOT / "docs" / "week2.md").read_text(encoding="utf-8")
    assert "순차 1, 동시 21" in week2 and "4건 중 2건은 Agent가 수정안을 못 찾아" in week2


def test_day12_adr005_numbers_match_records():
    adr = (PROJECT_ROOT / "docs" / "decisions" / "005-n8n.md").read_text(encoding="utf-8")
    red = {t: _day12(f"redeploy-{t}") for t in ("n8n", "api")}
    n8n_total = [r["total_seconds"] for r in red["n8n"]]
    n8n_wait = [r["steps"][-1]["seconds"] for r in red["n8n"]]
    api_total = [r["total_seconds"] for r in red["api"]]
    assert (n8n_total, n8n_wait, api_total) == ([46.3, 44.2], [8.8, 7.9], [4.4, 2.7])
    assert red["api"][0]["steps"][0]["seconds"] == 3.5
    assert "46.3초, 44.2초 (그중 n8n 재시작 후 응답까지 8.8초, 7.9초)" in adr and "빌드 3.5초" in adr
    assert "4.4초 (응답 확인 잘못, 아래), 2.7초" in adr
    # 바꾼 줄 수 (규칙 / 테스트)
    def changed(diff_name):
        counts, current = {}, None
        for line in (PROJECT_ROOT / "docs" / "decisions" / "005" / diff_name).read_text(encoding="utf-8").splitlines():
            if line.startswith("diff --git"):
                current = line.split()[2]
            elif line[:1] in "+-" and not line.startswith(("+++", "---")):
                counts[current] = counts.get(current, 0) + 1
        return counts
    assert changed("rule-in-n8n.diff") == {"a/n8n/code/intake_filter.js": 4, "a/tests/test_n8n_flows.py": 12}
    assert changed("rule-in-code.diff") == {"a/src/secure_fin_agent/orchestrator/app.py": 7, "a/tests/test_agent_worker.py": 9}
    assert "| n8n | 4 / 12 |" in adr and "| 코드 (접수 API) | 7 / 9 |" in adr
    week2 = (PROJECT_ROOT / "docs" / "week2.md").read_text(encoding="utf-8")
    assert "재시작 후 응답까지 7.9~8.8초" in week2 and "깨끗한 비교 값이 없다" in week2


def test_day12_after_review_recheck_matches_records():
    base = PROJECT_ROOT / "data" / "pipeline" / "after-review"
    (summary,) = [json.loads(f.read_text(encoding="utf-8")) for f in base.glob("day12-summary-*.json")]
    runs = sorted((r["concurrency"], r["n8n_forwarded"], r["incidents"], r["agent_calls"]) for r in summary["runs"])
    assert runs == [(1, 1, 1, 1), (20, 22, 1, 1)]
    (click,) = [json.loads(f.read_text(encoding="utf-8")) for f in base.glob("day12-click-*.json")]
    actors = [h["actor"] for h in click["history"] if h["to"] in ("awaiting_approval", "approved")]
    assert click["final_state"] == "approved" and len(set(actors)) == 2 and all(a.startswith("mattermost:") for a in actors)
    week2 = (PROJECT_ROOT / "docs" / "week2.md").read_text(encoding="utf-8")
    assert "동시 20개 22, 순차 1" in week2


def test_day12_committed_recheck_matches_records():
    base = PROJECT_ROOT / "data" / "pipeline" / "committed"
    summary = json.loads(max(base.glob("day12-summary-*.json")).read_text(encoding="utf-8"))   # 마지막 집계 = 4회 전체
    assert summary["provenance"] == {"git_commit": "d02add1eef1d4975dd327a86f08c02c2e4408442", "dirty": False}
    runs = sorted((r["concurrency"], r["n8n_forwarded"], r["incidents"], r["agent_calls"]) for r in summary["runs"])
    assert runs == [(1, 1, 1, 1)] * 3 + [(20, 21, 1, 1)]
    finals = sorted(s for r in summary["runs"] for s in r["final_states"])
    assert finals == ["approved", "failed", "failed", "failed"]
    (click,) = [json.loads(f.read_text(encoding="utf-8")) for f in base.glob("day12-click-*.json")]
    assert click["agent_result"]["agent_status"] == "unverified_candidate" and not click["provenance"]["dirty"]
    week2 = (PROJECT_ROOT / "docs" / "week2.md").read_text(encoding="utf-8")
    assert "같은 알림 100번 × 4회(순차 3, 동시 20개 1) 모두 장애 1건·Agent 호출 1번, n8n이 넘긴 수는 순차 1·동시 21" in week2
    assert "4건 중 3건은 Agent가 수정안을 못 찾아" in week2


def test_day13_server_guardrails_match_records():
    (g,) = [json.loads(f.read_text(encoding="utf-8"))
            for f in (PROJECT_ROOT / "data" / "pipeline" / "day13").glob("day13-guardrails-*.json")]
    assert g["all_pass"] and g["final_state"] == "deployed" and len(g["steps"]) == 8
    assert [s["status"] for s in g["steps"]] == [200, 403, 403, 200, 409, 200, 200, 200]
    assert g["steps"][-1]["body"]["entries"] == g["steps"][-1]["body"]["sealed"] == 7
    assert [h["actor"].split(":")[0] for h in g["history"] if h["to"] in ("awaiting_approval", "approved", "deployed")] == [
        "mattermost", "mattermost", "deploy"]
    week2 = (PROJECT_ROOT / "docs" / "week2.md").read_text(encoding="utf-8")
    assert "승인된 장애 1건으로 8단계를 확인했고" in week2 and "반영 후 이력 7개 모두 봉인" in week2
    assert "서버 실행은 모두 커밋 전 코드다 (기록의 `dirty: true`)" in week2 and g["provenance"]["dirty"]


def test_day13_final_server_run_matches_records():
    base = PROJECT_ROOT / "data" / "pipeline" / "day13-final"
    (g,) = [json.loads(f.read_text(encoding="utf-8")) for f in base.glob("day13-guardrails-*.json")]
    assert g["all_pass"] and [s["status"] for s in g["steps"]] == [200, 403, 403, 200, 409, 200, 200, 200]
    summary = json.loads(max(base.glob("day12-summary-*.json")).read_text(encoding="utf-8"))
    runs = sorted((r["concurrency"], r["incidents"], r["agent_calls"]) for r in summary["runs"])
    assert runs == [(1, 1, 1)] + [(20, 1, 1)] * 5
    causes = sorted(json.loads(f.read_text(encoding="utf-8"))["agent_result"]["root_cause"]["function"]
                    for d in ("day13", "day13-final") for f in (PROJECT_ROOT / "data" / "pipeline" / d).glob("day12-click-*.json"))
    assert causes == ["_scrub", "mask_account"]
    week2 = (PROJECT_ROOT / "docs" / "week2.md").read_text(encoding="utf-8")
    assert "같은 폴더의 알림 기록 6회(동시 20개 5회, 순차 1회)는 모두 장애 1건·Agent 호출 1번이다" in week2
    assert "원인(`_scrub`, `mask_account`)이 틀렸는데" in week2


def test_day14_e2e_matches_records():
    (d,) = [json.loads(f.read_text(encoding="utf-8")) for f in (PROJECT_ROOT / "data" / "pipeline" / "day14").glob("day14-e2e-*.json")]
    assert d["attempts_planned"] == 3 and d["tried"] == 1 and d["deployed"] == 1 and d["provenance"]["dirty"]
    (row,) = d["rows"]
    assert (row["trigger_status"], row["received_s"], row["agent_done_s"], row["deployed_s"], row["after_trigger_status"]) == (
        500, 2.0, 32.0, 38.6, 200)
    assert row["agent_result"]["agent_status"] == "unverified_candidate" and "요청 200" in row["verifier_rule"]
    assert row["agent_result"]["root_cause"]["function"] == "business_income_withholding"
    assert '+LOCAL_INCOME_TAX_RATIO = Decimal("0.10")' in row["agent_result"]["diff"]
    assert [c["who"] for c in row["clicks"]] == ["verifier1", "approver1"] and row["deployer"]["step"] == "deployed"
    assert row["audit"] == {"ok": True, "entries": 7, "sealed": 7, "reason": ""}
    week2 = (PROJECT_ROOT / "docs" / "week2.md").read_text(encoding="utf-8")
    assert "38.6초에 반영 완료" in week2 and "32초 뒤 Agent 결과(근거 약함)" in week2 and "(1회 시도, 1회 반영)" in week2


def test_retro_week2_claim_about_approved_pilot_fixes():
    clicks = [json.loads(f.read_text(encoding="utf-8")) for f in (PROJECT_ROOT / "data" / "pipeline").rglob("day12-click-*.json")]
    approved = [c["agent_result"] for c in clicks if c["final_state"] == "approved"]
    assert len(approved) == 5 and all(a["agent_status"] == "unverified_candidate" for a in approved)
    assert not any("ACCOUNT_DIGITS" in a["root_cause"]["function"] for a in approved)
    retro = (PROJECT_ROOT / "docs" / "retro-week2.md").read_text(encoding="utf-8")
    assert "승인까지 간 수정안 5건 모두" in retro


def test_retro_week2_alert_storm_numbers():
    latest = {}
    for f in (PROJECT_ROOT / "data" / "pipeline").rglob("day12-summary-*.json"):
        latest[f.parent] = max(latest.get(f.parent, f), f)   # 폴더마다 마지막 집계(앞 집계를 포함)
    runs = [r for f in latest.values() for r in json.loads(f.read_text(encoding="utf-8"))["runs"]]
    assert len(runs) == 16 and all((r["incidents"], r["agent_calls"]) == (1, 1) for r in runs)
    assert {r["n8n_forwarded"] for r in runs if r["concurrency"] == 20} == {20, 21, 22}
    retro = (PROJECT_ROOT / "docs" / "retro-week2.md").read_text(encoding="utf-8")
    alerts = list((PROJECT_ROOT / "data" / "pipeline").rglob("day12-alerts-*.json"))
    assert len(alerts) == 17 and all(len(json.loads(f.read_text(encoding="utf-8"))["incident_ids"]) == 1 for f in alerts)
    assert "기록된 실행 17회 모두, 집계 파일 기준 16회" in retro and "n8n 통과 20~22" in retro


def test_day14_committed_rerun_matches_records():
    base = PROJECT_ROOT / "data" / "pipeline" / "day14-committed"
    (d,) = [json.loads(f.read_text(encoding="utf-8")) for f in base.glob("day14-e2e-*.json")]
    assert d["provenance"] == {"git_commit": "c22b1c5d58d21ea73520def0287e90511a5b0902", "dirty": False}
    assert (d["attempts_planned"], d["tried"], d["deployed"]) == (3, 1, 1)
    (row,) = d["rows"]
    assert (row["trigger_status"], row["received_s"], row["agent_done_s"], row["deployed_s"], row["after_trigger_status"]) == (
        500, 2.0, 222.1, 231.6, 200)
    assert row["agent_result"]["root_cause"]["function"] == "LOCAL_INCOME_TAX_RATIO" and "요청 200" in row["verifier_rule"]
    assert row["audit"] == {"ok": True, "entries": 7, "sealed": 7, "reason": ""} and row["deployer"]["step"] == "deployed"
    week2 = (PROJECT_ROOT / "docs" / "week2.md").read_text(encoding="utf-8")
    assert "222.1초 뒤 Agent 결과(근거 약함)" in week2 and "231.6초에 반영" in week2


def test_mutmut_tests_dir_matches_current_run_tests():
    # pyproject의 tests_dir과 mutation_guards의 지금 목록이 다르면, 기록에 적힌 테스트와 실제로 돌린 테스트가 달라진다
    import tomllib
    cfg = tomllib.loads((mg.PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["mutmut"]
    assert cfg["tests_dir"] == mg.TESTS
    assert sorted(cfg["paths_to_mutate"]) == sorted(mg.SOURCES)


def test_day20_index_numbers_match_the_record():
    # Day 20 최적화 문장의 숫자는 결과 파일에서 계산한 값과 같아야 한다 (CLAUDE.md §1)
    import re
    d = json.loads((PROJECT_ROOT / "data" / "eval" / "opt" / "index-20261201-191730.json").read_text(encoding="utf-8"))
    before, after = d["conditions"]["before_reload_each"], d["conditions"]["after_reuse"]
    rng = lambda rows, k: f"{min(r[k] for r in rows[1:]):.2f}~{max(r[k] for r in rows[1:]):.2f}"
    want = (f"두 번째 장애부터 색인 생성 {rng(before, 'total_s')}초 → {rng(after, 'total_s')}초 "
            f"(모델 로드 {rng(before, 'encoder_seconds')}초 → {max(r['encoder_seconds'] for r in after[1:]):.1f}초). "
            f"첫 장애의 모델 로드는 {before[0]['encoder_seconds']:.2f}초(전)·{after[0]['encoder_seconds']:.2f}초(후)로 부하에 따라 크게 달라 비교하지 않는다")
    text = (PROJECT_ROOT / "docs" / "week3.md").read_text(encoding="utf-8")
    got = re.search(r"<!-- opt:begin -->(.*?)<!-- opt:end -->", text).group(1)
    assert got == want and d["dirty"] is False


def test_verdict_inheritance_on_the_same_run_inherits_everything(tmp_path, monkeypatch):
    # Day 18: 3차 실행은 같은 변형(같은 함수·같은 줄 변경)의 2차 판정을 물려받는다. 같은 결과를 넣으면 모두 물려받아야 한다
    import yaml
    monkeypatch.setitem(mg.RUNS, "self-check", mg.RUNS["linux-after"])
    monkeypatch.setitem(mg.VERDICT_FILES, "self-check", tmp_path / "v.yaml")
    how = mg.inherit("self-check", "linux-after")
    old = yaml.safe_load(mg.VERDICT_FILE.read_text(encoding="utf-8"))
    new = yaml.safe_load((tmp_path / "v.yaml").read_text(encoding="utf-8"))
    assert how.get("pending", 0) == 0 and new["mutants"] == old["mutants"]


def test_agent_eval_v3_doc_table_matches_runs():
    from secure_fin_agent.eval import agent_eval_v3 as v

    runs = v.load_runs()
    if not runs:
        pytest.skip("v3 결과 없음")
    text = v.DOC.read_text(encoding="utf-8")
    table = text[text.index(v.BEGIN) + len(v.BEGIN):text.index(v.END)].strip()
    assert table == v.render_markdown(runs).strip(), "표를 손으로 고쳤거나 결과가 바뀜 → agent_eval_v3 report"


def test_agent_eval_v3_interpretation_claims_match_results():
    # docs/agent-eval-v3.md '해석'의 숫자·행 사실을 결과 파일로 다시 확인한다
    from secure_fin_agent.eval import agent_eval_v3 as v

    runs = [r for r in v.load_runs() if r["complete"]]
    if not runs:
        pytest.skip("v3 결과 없음")
    text = v.DOC.read_text(encoding="utf-8")
    avg = v.averaged_runs(runs)
    by = {(r["condition"], r["run"]): {x["id"]: x for x in r["rows"]} for r in runs}

    def mean(c, k):
        return sum(r["summary"][k] for r in avg[c]) / len(avg[c])

    fixes = {c: f"{mean(c, 'fix_ok'):.2f}" for c in ("llm_only", "rag", "agent", "agent_strict", "agent_guarded")}
    assert fixes == {"llm_only": "4.00", "rag": "4.00", "agent": "3.33", "agent_strict": "3.00", "agent_guarded": "3.00"}
    assert all(f"{c} {x}" in text for c, x in fixes.items())
    ratios = tuple(f"{mean('agent', k) / mean('llm_only', k):.1f}" for k in ("llm_calls", "prompt_tokens", "output_tokens"))
    assert ratios == ("4.6", "1.8", "8.3")
    assert "LLM 호출 4.6배, 입력 토큰 1.8배, 출력 토큰 8.3배" in text
    assert f"{mean('llm_only', 'fix_ok') - mean('agent', 'fix_ok'):.2f}" == "0.67" and "0.67건 적었고" in text
    # 기준선·붙들 장애: 3회 응답 원문이 같고, 응답 시간은 다르다 (캐시가 아님)
    for c in ("llm_only", "rag"):
        rows = [by[(c, n)] for n in (1, 2, 3)]
        assert all(rows[0][i]["raw"] == rows[1][i]["raw"] == rows[2][i]["raw"] for i in rows[0]), c
        assert len({tuple(r[i]["latency_s"] for i in sorted(r)) for r in rows}) == 3, c
    agents = [(c, n) for c in ("agent", "agent_strict", "agent_guarded") for n in (1, 2, 3)]
    # 02: Agent 9행 모두 확장자 없는 경로로 money.py를 읽지 못함, llm_only만 성공
    assert all("fin_service/money: 파일 없음" in json.dumps(by[k]["02"], ensure_ascii=False) and not by[k]["02"]["fix_ok"] for k in agents)
    assert all(by[("llm_only", n)]["02"]["fix_ok"] for n in (1, 2, 3))
    # 05: 9행 모두 F인데 숨긴 채점 실패, 9회차 모두 후보인데 숨긴 채점 실패 1건 이상
    assert all(by[k]["05"]["agent_status"] == "fixed_candidate" and not by[k]["05"]["fix_ok"] for k in agents)
    assert all(any(x["agent_status"] in v.CANDIDATES and not x["fix_ok"] for x in by[k].values()) for k in agents)
    # find 허용 적용 4행, 모두 수정 실패. 차이 난 유일한 행(agent 2회 08)에는 적용 없음
    norm = sorted((k, i) for k in agents for i, x in by[k].items() if x.get("normalized_applies"))
    assert norm == [(("agent", 1), "11"), (("agent", 3), "11"), (("agent_guarded", 1), "04"), (("agent_guarded", 3), "04")]
    assert not any(by[k][i]["fix_ok"] for k, i in norm)
    diff = [(n, i) for n in (1, 2, 3) for i in by[("agent", n)] if by[("agent", n)][i]["fix_ok"] != by[("agent_strict", n)][i]["fix_ok"]]
    assert diff == [(2, "08")] and not by[("agent", 2)]["08"]["normalized_applies"]
    assert [sum(x.get("apply_only_failed") or 0 for x in by[(c, n)].values()) for c in ("agent", "agent_strict", "agent_guarded")
            for n in (1, 2, 3)] == [0, 0, 0, 2, 2, 1, 1, 1, 0]
    # 정책 거부: agent_guarded 3회 각 1건, 모두 11의 재현 테스트, agent도 11 실패
    denied = [(n, i, d["tool"]) for n in (1, 2, 3) for i, x in by[("agent_guarded", n)].items() for d in x.get("policy_denied") or []]
    assert denied == [(n, "11", "write_test") for n in (1, 2, 3)]
    assert not any(by[("agent", n)]["11"]["fix_ok"] for n in (1, 2, 3))
    # 붙들 장애
    st = {c: {h: "".join({"fixed_candidate": "F", "unverified_candidate": "U"}.get(by[(c, n)][h]["agent_status"], "-")
                         for n in (1, 2, 3)) for h in ("h1", "h2", "h3")} for c in ("alert_typed", "alert_untyped")}
    assert st == {"alert_typed": {"h1": "FFF", "h2": "---", "h3": "UUU"}, "alert_untyped": {"h1": "UUU", "h2": "UUU", "h3": "UUU"}}
    assert all("직전과 같은 수정안" in json.dumps(by[("alert_typed", n)]["h2"], ensure_ascii=False) for n in (1, 2, 3))
    for n in (1, 2, 3):   # h1: 두 조건 모두 floor_unit의 같은 줄을 고침. h2: 되돌려진 수정 = 예외 종류 없는 조건이 성공한 변경
        for c in ("alert_typed", "alert_untyped"):
            assert "-    return (amount / u).to_integral_value(rounding=ROUND_DOWN) * u" in by[(c, n)]["h1"]["result"]["diff"]
        fix = "return VatResult(int(total - vat), int(vat), int(total))"
        assert by[("alert_typed", n)]["h2"]["result"]["edits"][-1]["replace"] == fix
        assert "+    " + fix in by[("alert_untyped", n)]["h2"]["result"]["diff"] and by[("alert_untyped", n)]["h2"]["fix_ok"]
    assert not any(x["agent_status"] == "fixed_candidate" and not x["fix_ok"]
                   for c in ("alert_typed", "alert_untyped") for n in (1, 2, 3) for x in by[(c, n)].values())


def test_readme_resume_numbers_match_records():
    from secure_fin_agent.eval import agent_eval_v3 as v

    runs = [r for r in v.load_runs() if r["complete"]]
    if not runs:
        pytest.skip("v3 결과 없음")
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    retro = (PROJECT_ROOT / "docs" / "retro-week3.md").read_text(encoding="utf-8")
    avg = v.averaged_runs(runs)
    agent = [r["rows"] for r in avg["agent"]]
    vals = [r["summary"]["fix_ok"] for r in avg["agent"]]
    assert f"Agent 평균 {sum(vals) / 3:.2f}/11 (범위 {min(vals)}~{max(vals)})" in readme
    assert {r["summary"]["fix_ok"] for r in avg["llm_only"]} == {4} == {r["summary"]["fix_ok"] for r in avg["rag"]}
    causes = sorted({sum(x["cause_ok"] for x in rows) for rows in agent})
    assert f"Agent {causes[0]}~{causes[-1]}/11 (마지막 수정안 기준), LLM 단독 10/11" in readme
    assert {sum(x["cause_ok"] for x in r["rows"]) for r in avg["llm_only"]} == {10}
    attempts = {f"{sum(x['attempts'] for x in rows) / len(rows):.2f}" for rows in agent}
    assert attempts == {"2.18"} and "장애당 평균 2.18회" in readme
    bad = ", ".join(f"{sum(not x['fix_ok'] for x in rows if x['agent_status'] in v.CANDIDATES)}/"
                    f"{sum(x['agent_status'] in v.CANDIDATES for x in rows)}" for rows in agent)
    assert f"숨긴 테스트 실패 회차별 {bad}" in readme
    (e2e,) = [json.loads(f.read_text(encoding="utf-8")) for f in (PROJECT_ROOT / "data" / "pipeline").glob("day19-e2e-*.json")]
    text = json.dumps(e2e)
    assert "112.1" in text and "122.4" in text
    assert "Agent 결과 112.1초, 반영 122.4초" in readme and "122.4초" in retro
    (opt,) = [json.loads(f.read_text(encoding="utf-8")) for f in (PROJECT_ROOT / "data" / "eval" / "opt").glob("index-*.json")]
    before, after = (opt["conditions"][k][1:] for k in ("before_reload_each", "after_reuse"))
    rng = lambda xs: f"{min(xs):.2f}~{max(xs):.2f}"
    assert (rng([x["total_s"] for x in before]), rng([x["total_s"] for x in after])) == ("3.11~3.41", "0.18~0.24")
    assert all(x["encoder_seconds"] == 0 for x in after)
    case = (PROJECT_ROOT / "docs" / "case-study.md").read_text(encoding="utf-8")
    assert "Agent 3.33, LLM 단독 4.00, RAG 4.00" in case and "122.4초" in case
    for doc in (readme, retro, case):
        assert "3.11~3.41초 → 0.18~0.24초" in doc and "4.6배" in doc and "8.3배" in doc
    assert "agent 3.33, LLM 단독 4.00, RAG 4.00, find 허용 끔 3.00, 정책 계층 3.00" in retro


def test_day18_inheritance_summary_matches_verdicts(tmp_path, monkeypatch):
    # 3차 보고서의 "물려받음·새로 판정" 문장은 inherit를 다시 돌린 결과와 지금 판정 파일에서 나와야 한다
    import re
    from collections import Counter

    import yaml
    final = yaml.safe_load(mg.VERDICT_FILES["linux-day18"].read_text(encoding="utf-8"))
    monkeypatch.setitem(mg.VERDICT_FILES, "linux-day18", tmp_path / "v.yaml")
    how = mg.inherit()
    pend = [n for n, c in yaml.safe_load((tmp_path / "v.yaml").read_text(encoding="utf-8"))["mutants"].items() if c == mg.PENDING]
    c = Counter(final["reasons"][final["mutants"][n]]["verdict"] for n in pend)
    want = (f"생존 {sum(how.values())}개: 2차 판정 물려받음 {how['inherited']}, 규칙으로 판정 {how['rule']}, "
            f"새로 판정 {how['pending']} (남긴 공백 {c['gap']}, 동등 {c['equivalent']}, 일부러 검사 안 함 {c['untested']})")
    got = re.search(r"<!-- day18-inherit:begin -->(.*?)<!-- day18-inherit:end -->", mg.DOC.read_text(encoding="utf-8")).group(1)
    assert got == want


def test_external_mode_summary_matches_records():
    # Day 22: 외부 모드(Claude)와 내부 모드를 같은 커밋에서 1회씩 실행한 탐색 결과. 문서 문장은 기록 파일에서 나와야 한다
    import re
    from collections import Counter

    from secure_fin_agent.egress.claude import PRICES
    ext = [json.loads(f.read_text(encoding="utf-8")) | {"_file": f.stem.split("-", 1)[1]}
           for f in sorted((PROJECT_ROOT / "data" / "eval" / "agent_external" / "exploratory").glob("*-20261202-*.json"))]
    inn = [json.loads(f.read_text(encoding="utf-8"))
           for f in sorted((PROJECT_ROOT / "data" / "eval" / "agent" / "exploratory").glob("*-20261202-*.json"))]
    audit = [json.loads(x) for x in (PROJECT_ROOT / "data" / "egress" / "ext-day22.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(ext) == len(inn) == 4 and {r["case"] for r in ext} == {r["case"] for r in inn} == {"pilot", "dev1", "dev2", "dev3"}
    commits = {r["commit"] for r in ext + inn}
    assert len(commits) == 1
    (model,) = {r["requested_model"] for r in ext}
    assert all(r["served_models"] == [model] for r in ext)
    ok = lambda rs: [r["case"] for r in rs if (r["hidden_grade"] or {}).get("passed")]
    # 감사 기록과 실행 기록이 호출 단위로 같은지: 실행 시각 순서로 이어 붙인 (입력, 출력) 토큰 수열이 감사 기록과 같아야 한다
    by_time = sorted(ext, key=lambda r: r["_file"])
    assert [(e["prompt_tokens"], e["output_tokens"]) for r in by_time for e in r["llm_log"]] == \
        [(e["prompt_tokens"], e["output_tokens"]) for e in audit]
    pin, pout = PRICES[model]
    ti, to = sum(e["prompt_tokens"] for e in audit), sum(e["output_tokens"] for e in audit)
    masked = Counter()
    for e in audit:
        masked.update(e.get("masked") or {})
    want = (f"같은 커밋(`{next(iter(commits))[:7]}`)·같은 그래프·bwrap 샌드박스에서 PILOT과 개발용 버그 3개를 1회씩: "
            f"외부 모드({model}) {len(ok(ext))}/4 숨긴 채점 통과, 내부 모드(qwen3.5:9b) {len(ok(inn))}/4 ({', '.join(ok(inn))}). "
            f"외부 호출 {len(audit)}회, 입력 {ti:,}·출력 {to:,} 토큰, 단가표 기준 약 ${(ti * pin + to * pout) / 1e6:.2f}. "
            f"전송 거부 {sum(not e['sent'] for e in audit)}회, 대체 건수(호출별 합) 계좌 {masked['account']}·주민번호 {masked['rrn']}")
    assert {r["model"] for r in inn} == {"qwen3.5:9b"}
    got = re.search(r"<!-- ext:begin -->(.*?)<!-- ext:end -->", (PROJECT_ROOT / "docs" / "week3.md").read_text(encoding="utf-8")).group(1)
    assert got == want
    ops = f"외부 호출 {len(audit)}회, 전송 거부 {sum(not e['sent'] for e in audit)}회, 단가표 기준 약 ${(ti * pin + to * pout) / 1e6:.2f}"
    for name in ("README.md", "docs/case-study.md", "docs/retro-week3.md"):
        doc = (PROJECT_ROOT / name).read_text(encoding="utf-8")
        assert ops in doc or ops.replace("외부 호출", "호출") in doc, name
        assert "4/4" not in doc, f"{name}: 개발용 버그 탐색 실행의 통과 수는 요약 문서에 쓰지 않는다 (CLAUDE.md §2)"


def test_day18_mutation_summary_in_docs():
    # 3차 뮤테이션 요약 숫자(README·케이스 스터디·회고·주간 기록)는 결과 파일과 판정 파일에서 나와야 한다
    import yaml
    g, old = GUARD_RUNS["linux-day18"], GUARD_RUNS["linux-after"]
    score = lambda r: f"{100 * sum(s == 'killed' for s in r['statuses'].values()) / len(r['statuses']):.1f}%"
    v = yaml.safe_load(mg.VERDICT_FILES["linux-day18"].read_text(encoding="utf-8"))
    old_v = yaml.safe_load(mg.VERDICT_FILE.read_text(encoding="utf-8"))
    # 새로 판정한 변형 = 2차 판정에서 물려받지도, 규칙 이유도 아닌 것 (inherit 결과와 같은 기준: 위 테스트)
    rules = {c for c, r in v["reasons"].items() if r.get("rule")}
    inherited = {(mg._func_of(n), s["minus"], s["plus"]) for n, s in old["survivors"].items() if n in old_v["mutants"]}
    new = [n for n, s in g["survivors"].items()
           if (mg._func_of(n), s["minus"], s["plus"]) not in inherited and v["mutants"][n] not in rules]
    gaps = sum(v["reasons"][v["mutants"][n]]["verdict"] == "gap" for n in new)
    head = f"변형 {len(g['statuses'])}개, 점수 {score(g)} (2차 {score(old)})"
    tail = f"새로 판정한 생존 {len(new)}개 중 {gaps}개가 남긴 공백"
    for name in ("docs/case-study.md", "docs/retro-week3.md", "docs/week3.md"):
        doc = (PROJECT_ROOT / name).read_text(encoding="utf-8")
        assert head in doc and tail in doc, name
    assert f"뮤테이션 재측정({score(g)}, 2차 {score(old)})" in (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")


def test_day23_followup_matches_lists_and_doc():
    # Day 23: 안전 관련 공백 11개 코드의 생존 변형만 다시 돌린 결과. 문서 문장은 목록 파일과 결과 파일에서 나와야 한다
    import re

    import yaml
    g = GUARD_RUNS["linux-day18"]
    fu = g["followup"]
    v = yaml.safe_load(mg.VERDICT_FILES["linux-day18"].read_text(encoding="utf-8"))
    round1 = (PROJECT_ROOT / "eval" / "mutation" / "rerun-day23.txt").read_text(encoding="utf-8").split()
    round2 = (PROJECT_ROOT / "eval" / "mutation" / "rerun-day23-round2.txt").read_text(encoding="utf-8").split()
    assert sorted(fu["rerun_killed"] + fu["rerun_survived"]) == sorted(round1)
    assert set(round2) <= set(round1) and len(set(round2)) == len(round2)
    codes = {v["mutants"][n] for n in round1}
    assert all(v["reasons"][c]["verdict"] == "gap" for c in codes)
    # 목록 = 이 코드들에 해당하는 생존 변형 전부 (일부만 골라 돌리지 않음)
    assert sorted(round1) == sorted(n for n in g["survivors"] if v["mutants"][n] in codes)
    # 1회차 변형별 결과 (서버 mutmut 출력에서 뽑은 파일): 57개 전부, 생존 = 2회차 목록
    res = [ln.split() for ln in (PROJECT_ROOT / "eval" / "mutation" / "rerun-day23-round1-result.txt")
           .read_text(encoding="utf-8").splitlines() if ln and not ln.startswith("#")]
    assert sorted(n for _, n in res) == sorted(round1) and {s for s, _ in res} <= {"killed", "survived"}
    assert sorted(n for s, n in res if s == "survived") == sorted(round2)
    killed1 = sum(s == "killed" for s, _ in res)
    want = (f"다시 돌린 생존 변형 {len(round1)}개 (이유 코드 {len(codes)}개): 1회차 잡힘 {killed1}, "
            f"1회차에 살아남은 {len(round2)}개에 테스트를 더한 2회차 뒤 잡힘 {len(fu['rerun_killed'])}, "
            f"여전히 생존 {len(fu['rerun_survived'])}")
    doc = mg.DOC.read_text(encoding="utf-8")
    listed = re.search(r"<!-- day23-codes:begin -->(.*?)<!-- day23-codes:end -->", doc).group(1)
    assert set(re.findall(r"`([A-Z_]+)`", listed)) == codes            # 문서의 코드 목록 = 다시 돌린 변형의 코드
    assert re.search(r"<!-- day23:begin -->(.*?)<!-- day23:end -->", doc).group(1) == want
    gaps = sum(v["reasons"][v["mutants"][n]]["verdict"] == "gap" for n in g["survivors"])
    assert f"남은 공백 {gaps - len(fu['rerun_killed'])}개" in doc


def test_day24_deployer_isolation_records_match_docs():
    # Day 24: 배포 담당 격리 점검(20가지, 커밋된 코드, 대조 포함)과 격리된 끝까지 시연. 문서 숫자는 기록에서
    import re
    base = PROJECT_ROOT / "data" / "pipeline"
    (iso,) = [json.loads(f.read_text(encoding="utf-8")) for f in (base / "day24").glob("deployer-isolation-*.json")]
    assert iso["all_pass"] and not iso["dirty"] and iso["commit"].startswith("fe769eb")
    assert all(r["pass"] for r in iso["results"]) and all(r.get("control_present", True) for r in iso["results"])
    n = len(iso["results"])
    week3 = (PROJECT_ROOT / "docs" / "week3.md").read_text(encoding="utf-8")
    runbook = (PROJECT_ROOT / "docs" / "demo-runbook.md").read_text(encoding="utf-8")
    challenges = (PROJECT_ROOT / "docs" / "challenges.md").read_text(encoding="utf-8")
    assert f"격리 안에서 시도 {n}가지 모두 기대대로" in week3 and f"`all_pass True` ({n}가지)" in runbook
    assert f"격리 안 시도 {n}가지가 모두 기대대로" in challenges
    (e2e,) = [json.loads(f.read_text(encoding="utf-8")) for f in base.glob("day24-e2e-*.json")]
    assert e2e["runner_isolated"] and e2e["deployer_isolated"] and e2e["attempts_planned"] == 3
    (row,) = e2e["rows"]
    assert row["outcome"] == "반영" and row["deployer"]["step"] == "deployed" and row["after_trigger_status"] == 200
    assert row["history"][-1]["actor"] == "deploy:deployer" and row["audit"]["ok"]
    sentence = (f"첫 시도에서 반영. Agent 결과 {row['agent_done_s']}초, 반영 {row['deployed_s']}초, "
                f"감사 이력 {row['audit']['entries']}개 모두 봉인")
    assert row["audit"]["entries"] == row["audit"]["sealed"] and sentence in week3
    assert re.search(r"day24-e2e-\d{8}-\d{6}\.json`, 커밋 fe769eb", week3)


def test_commit_map_resolves_every_cited_commit():
    # 2026-12-02 이력 재작성: 기록·문서의 커밋 해시는 측정 당시 값을 유지한다. 대응표가 모든 인용을 지금 커밋으로 이어야 한다
    import re
    import subprocess

    def exists(rev: str) -> bool:
        return subprocess.run(["git", "cat-file", "-e", f"{rev}^{{commit}}"], cwd=PROJECT_ROOT, capture_output=True,
                              check=False).returncode == 0

    m = commit_map()
    assert len(set(m.values())) == len(m)
    history = subprocess.run(["git", "rev-list", "--reverse", "HEAD"], cwd=PROJECT_ROOT, capture_output=True, text=True,
                             check=True).stdout.split()
    assert history[:len(m)] == list(m.values())          # 재작성된 커밋이 지금 이력의 앞부분과 순서대로 같다
    files = subprocess.run(["git", "ls-files", "data", "eval", "docs", "tests"], cwd=PROJECT_ROOT, capture_output=True,
                           text=True, check=True).stdout.split()
    pat = re.compile(r"(?:\"(?:git_)?commit(?:_full)?\"|code_commit|HEAD|커밋|commit)[\": =`(]*([0-9a-f]{7,40})(?![0-9a-f])")
    cited = set()
    for f in files:
        try:
            cited |= set(pat.findall((PROJECT_ROOT / f).read_text(encoding="utf-8")))
        except (UnicodeDecodeError, IsADirectoryError):
            continue
    cited |= {MEASURED_SOURCES_COMMIT, *MEASURED_BY_RUN.values()}
    assert len(cited) >= 30
    missing = sorted(h for h in cited if not exists(current_commit(h)))
    assert not missing, f"지금 이력에서 찾을 수 없는 인용 커밋: {missing}"
    week3 = (PROJECT_ROOT / "docs" / "week3.md").read_text(encoding="utf-8")
    assert f"커밋 {len(m)}개의 해시가 모두 바뀌었다" in week3

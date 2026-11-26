"""Day 7 기준선 측정 도구 테스트 (LLM 없이). 수정안 적용·원인 채점·프롬프트 누출·깨진 코드 채점."""
import shutil

import pytest

from secure_fin_agent.eval import baseline, incidents


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    shutil.copytree(incidents.SERVICE_ROOT, root, ignore=incidents.WORKSPACE_IGNORE)
    return root


def test_apply_patch_success_and_atomic(ws):
    money = ws / "fin_service" / "money.py"
    before = money.read_text(encoding="utf-8")
    edits = [{"file": "fin_service/money.py", "find": "ROUND_DOWN", "replace": "X"}]  # 여러 번 나옴 → 거부
    assert "번 나옴" in baseline.apply_patch(ws, edits)
    ok = {"file": "fin_service/money.py", "find": "def floor_won(", "replace": "def floor_won("}
    bad = {"file": "fin_service/money.py", "find": "없는 문자열", "replace": "x"}
    assert baseline.apply_patch(ws, [ok, bad]).startswith("edit1")
    assert money.read_text(encoding="utf-8") == before  # 하나라도 실패하면 아무것도 안 바뀜
    assert baseline.apply_patch(ws, [ok]) == "applied"


@pytest.mark.parametrize("path", ["tests/test_tax.py", "../x.py", "/etc/passwd", "fin_service/../tests/test_tax.py",
                                  "fin_service/없는파일.py"])
def test_apply_patch_rejects_outside_service(ws, path):
    assert "허용되지 않거나" in baseline.apply_patch(ws, [{"file": path, "find": "a", "replace": "b"}])


def test_apply_patch_no_edits(ws):
    assert baseline.apply_patch(ws, []) == "no_edits"


def test_cause_chunk_mapping(ws):
    good = {"root_cause": {"file": "fin_service/fx.py", "function": "FxRates.quote"}}
    assert baseline.cause_chunk(good, ws) == "fin_service/fx.py::FxRates.quote"
    const = {"root_cause": {"file": "fin_service/tax.py", "function": "VAT_RATE"}}
    assert baseline.cause_chunk(const, ws) == "fin_service/tax.py::<module>"
    for bad in (None, {}, {"root_cause": {"file": "fin_service/fx.py", "function": "없는함수"}}):
        assert baseline.cause_chunk(bad, ws) is None


def test_gold_is_changed_chunks():
    s = incidents.load_scenarios()
    assert baseline.changed_chunks(s["01"]) == ["fin_service/tax.py::<module>"]
    assert "fin_service/transfer.py::TransferService.interbank_fee" in baseline.changed_chunks(s["07"])


def test_prompt_has_no_answers_or_tests(tmp_path):
    ws = incidents.prepare("07", tmp_path / "ws")
    msgs = baseline.build_messages(incidents.load_scenarios()["07"]["symptom"], baseline.code_context(ws), None)
    text = "\n".join(m["content"] for m in msgs)
    assert "root_cause" not in text.split("## 장애 접수")[1]  # 사용자 메시지에 정답 필드 없음
    assert "def test_" not in text and "scenarios.yaml" not in text and "used_this_month >" in text  # 버그 든 코드 포함


def test_rag_messages_include_knowledge():
    msgs = baseline.build_messages("증상", "코드", [{"title": "RB-02 > 정책", "text": "1회 한도"}])
    assert "사내 문서 검색 결과" in msgs[1]["content"] and "RB-02 > 정책" in msgs[1]["content"]


def test_broken_patch_is_graded_as_error_not_crash(tmp_path):
    ws = incidents.prepare("03", tmp_path / "ws")
    (ws / "fin_service" / "money.py").write_text("this is not python", encoding="utf-8")
    out = incidents.grade("03", ws)
    assert (out["passed"], out["status"]) == (False, "error")


def test_summary_counts():
    rows = [{"cause_ok": True, "cause_related": True, "fix_ok": False, "patch": "applied", "parse_error": None,
             "latency_s": 10, "status": "ok"},
            baseline.error_row("02", RuntimeError("timeout"))]
    s = baseline.summarize(rows)
    assert (s["cause_acc"], s["fix_rate"], s["patch_applied"], s["errors"], s["cause_related"]) == (0.5, 0.0, 1, 1, 1)


def _run(mode, run, commit="abc", digest="d1", rows=None):
    rows = rows or [{"id": "01", "cause_ok": True, "fix_ok": True, "cause_related": True},
                    {"id": "02", "cause_ok": False, "fix_ok": False, "cause_related": False}]
    summary = {"n": 2, "cause_acc": 0.5, "cause_related": 1, "fix_rate": 0.5, "patch_applied": 1, "parse_errors": 0,
               "cause_unmapped": 0, "errors": 0, "avg_latency_s": 1.0}
    return {"mode": mode, "run": run, "complete": True, "rows": rows, "summary": summary,
            "provenance": {"git_commit": commit, "model_digest": digest, "prompt_version": "b2", "model": "m"}}


def test_render_tables_and_rerun_agreement():
    flipped = [{"id": "01", "cause_ok": False, "fix_ok": True, "cause_related": False},
               {"id": "02", "cause_ok": False, "fix_ok": False, "cause_related": False}]
    md = baseline.render_markdown([_run("llm_only", 1), _run("rag", 1), _run("llm_only", 2, rows=flipped)])
    assert "| llm_only | 1/2 | 1/2 | 1/2 |" in md
    assert "| 01 | O / O | X / O | O / O |" in md  # llm_only run1, run2, rag run1
    assert "- llm_only: run1 대 run2 1/2 ['01']" in md
    assert "| llm_only | 1 | 0 | 0 | 1 |" in md  # 2x2


def test_render_refuses_mixed_conditions():
    with pytest.raises(ValueError, match="다름"):
        baseline.render_markdown([_run("llm_only", 1), _run("rag", 1, commit="zzz")])


def test_next_run_path_never_overwrites(tmp_path, monkeypatch):
    monkeypatch.setattr(baseline, "OUT_DIR", tmp_path)
    first = baseline.next_run_path("llm_only", "abc")
    first.write_text("x")
    assert baseline.next_run_path("llm_only", "abc").name.endswith("__run2.jsonl")


@pytest.mark.parametrize("file,function,expected", [
    ("tax.py", "VAT_RATE", "fin_service/tax.py::<module>"),
    ("./fin_service/fx.py", "FxRates.quote()", "fin_service/fx.py::FxRates.quote"),
    ("fin_service/tax.py", "fin_service.tax.vat_from_supply", "fin_service/tax.py::vat_from_supply"),
    ("fin_service/tax.py", "tax.vat_from_supply", "fin_service/tax.py::vat_from_supply"),
])
def test_cause_name_normalization(ws, file, function, expected):
    assert baseline.cause_chunk({"root_cause": {"file": file, "function": function}}, ws) == expected


def test_cause_related_for_function_using_changed_constant(ws):
    gold = baseline.gold_for(incidents.load_scenarios()["01"])
    pred = {"root_cause": {"file": "fin_service/tax.py", "function": "vat_from_supply"}}
    chunk = baseline.cause_chunk(pred, ws)
    assert not baseline.cause_correct(pred, chunk, gold, ws) and baseline.cause_related(pred, chunk, gold, ws)
    other = {"root_cause": {"file": "fin_service/tax.py", "function": "corporate_tax_filing_deadline"}}
    assert not baseline.cause_related(other, baseline.cause_chunk(other, ws), gold, ws)


def test_apply_patch_rejects_non_python_and_bad_items(ws):
    assert "py만" in baseline.apply_patch(ws, [{"file": "fin_service/data/fx_rates.json", "find": "a", "replace": "b"}])
    assert "형식 오류" in baseline.apply_patch(ws, ["문자열 수정안"])


def test_gate_targets_cover_grading_inputs():
    names = {p.name for p in baseline.gate_targets()}
    assert {"expected_failures.json", "scenarios.yaml", "fin_service", "knowledge", "sandbox.py", "code_chunker.py",
            "incidents.py", "baseline.py"} <= names


def test_pilot_is_not_an_eval_scenario():
    # 형식 확인용 시험 버그가 평가 시나리오와 같은 위치를 건드리면 평가 문제로 프롬프트를 다듬는 셈이 된다
    pilot_targets = {(e["file"], e["find"]) for e in baseline.PILOT["edits"]}
    for sc in incidents.load_scenarios().values():
        assert not pilot_targets & {(e["file"], e["find"]) for e in sc["edits"]}


@pytest.mark.parametrize("scenario_key,function,expected", [
    ("pilot", "ACCOUNT_DIGITS", True),
    ("pilot", "ACCOUNT_RE", False),   # PILOT에서 모델이 실제로 고친 다른 상수 (같은 <module> 청크라 예전 규칙이면 정답 처리)
    ("pilot", "mask_text", False),    # PILOT에서 모델이 답한 함수 (상수를 쓰는 함수)
    ("01", "VAT_RATE", True),
    ("01", "TAX_TRUNCATION_UNIT", False),
    ("01", "vat_from_supply", False),  # 바뀐 청크가 아님
    ("02", "floor_won", True),
    ("09", "Won", True),
])
def test_cause_correct_requires_changed_name_for_module_chunk(ws, scenario_key, function, expected):
    sc = baseline.PILOT if scenario_key == "pilot" else incidents.load_scenarios()[scenario_key]
    gold = baseline.gold_for(sc)
    file = sc["edits"][0]["file"]
    pred = {"root_cause": {"file": file, "function": function}}
    assert baseline.cause_correct(pred, baseline.cause_chunk(pred, ws), gold) is expected


def test_module_names_come_from_top_level_lines_only():
    s = incidents.load_scenarios()
    assert baseline.gold_for(s["06"])["module_names"] == []  # 함수 안의 'foreign = ...' 는 최상위가 아님
    assert baseline.gold_for(s["01"])["module_names"] == ["VAT_RATE"]

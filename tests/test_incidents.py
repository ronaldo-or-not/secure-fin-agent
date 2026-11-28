"""장애 주입·평가 도구 자체의 회귀 테스트. 저장소의 서비스 코드는 건드리지 않고 임시 복사본에서만 돈다.

과거 버그
- 복구를 "바뀐 문자열을 다시 찾아 되돌리기"로 했더니, 코드를 삭제하는 시나리오(replace="")는 복구에 실패했다.
- 테스트 결과에서 'FAILED' 줄만 세서, 수집 오류로 테스트가 아예 안 돌아도 '깨진 테스트 0개'로 보였다.
- 일부 시나리오만 verify하면 나머지 시나리오의 채점 정답이 지워졌다.
- 이 테스트 자체가 저장소의 실제 서비스 코드를 바꿨다가 되돌리는 방식이었다 (중간에 죽으면 코드가 버그 상태로 남음).
"""
import ast
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from secure_fin_agent.eval import incidents

SCENARIOS = incidents.load_scenarios()


@pytest.fixture
def svc(tmp_path):
    root = tmp_path / "svc"
    shutil.copytree(incidents.SERVICE_ROOT, root, ignore=incidents.WORKSPACE_IGNORE)
    return root


def _snapshot(scenario: dict, root) -> dict[str, str]:
    return {e["file"]: (root / e["file"]).read_text(encoding="utf-8") for e in scenario["edits"]}


@pytest.mark.parametrize("scenario_id", list(SCENARIOS))
def test_inject_then_reset_restores_exact_original(scenario_id, svc, tmp_path):
    state = tmp_path / ".active"
    before = _snapshot(SCENARIOS[scenario_id], svc)
    incidents.inject(scenario_id, svc, state)
    assert _snapshot(SCENARIOS[scenario_id], svc) != before, "주입했는데 코드가 바뀌지 않음"
    assert incidents.reset(state) == scenario_id
    assert _snapshot(SCENARIOS[scenario_id], svc) == before
    assert not state.exists()


def test_cannot_inject_twice(svc, tmp_path):
    state = tmp_path / ".active"
    incidents.inject("01", svc, state)
    with pytest.raises(incidents.IncidentError, match="이미 시나리오 01"):
        incidents.inject("02", svc, state)


def test_failed_edit_leaves_no_partial_change(svc, tmp_path):
    bad = {"edits": [SCENARIOS["02"]["edits"][0], {"file": "fin_service/money.py", "find": "없는 문자열", "replace": "x"}]}
    before = (svc / "fin_service/money.py").read_text(encoding="utf-8")
    with pytest.raises(incidents.IncidentError, match="0번"):
        incidents.apply_edits(bad, svc)
    assert (svc / "fin_service/money.py").read_text(encoding="utf-8") == before


def test_collection_error_is_not_reported_as_zero_failures(svc):
    (svc / "fin_service" / "money.py").write_text("this is not python", encoding="utf-8")
    with pytest.raises(incidents.IncidentError, match="정상 실행하지 못함"):
        incidents.run_tests(svc)


def test_save_expected_merges_partial_results(tmp_path):
    path = tmp_path / "expected.json"
    incidents.save_expected({"01": ["a"], "02": ["b"]}, path)
    merged = incidents.save_expected({"02": ["c"]}, path)
    assert merged == {"01": ["a"], "02": ["c"]}
    assert json.loads(path.read_text()) == merged


def test_remove_tests_deletes_function_with_decorators(tmp_path):
    f = tmp_path / "test_x.py"
    f.write_text("import pytest\n\n\n@pytest.mark.parametrize('a', [1])\ndef test_hidden(a):\n    assert a\n\n\n"
                 "def test_kept():\n    pass\n", encoding="utf-8")
    incidents._remove_tests(f, {"test_hidden"})
    text = f.read_text(encoding="utf-8")
    assert "test_hidden" not in text and "parametrize" not in text and "def test_kept" in text


def test_remove_tests_also_removes_comment_block_above(tmp_path):
    f = tmp_path / "test_x.py"
    f.write_text("def test_kept():\n    pass\n\n\n# 변형 생존: `>` → `>=` (정답 힌트)\n# 두 번째 줄\n"
                 "def test_hidden():\n    pass\n", encoding="utf-8")
    incidents._remove_tests(f, {"test_hidden"})
    text = f.read_text(encoding="utf-8")
    assert "변형 생존" not in text and "두 번째 줄" not in text and "def test_kept" in text


def test_remove_tests_fails_loudly_when_name_missing(tmp_path):
    f = tmp_path / "test_x.py"
    f.write_text("def test_a():\n    pass\n", encoding="utf-8")
    with pytest.raises(incidents.IncidentError, match="찾지 못함"):
        incidents._remove_tests(f, {"test_b"})


def test_expected_failures_cover_every_scenario():
    expected = json.loads(incidents.EXPECTED_FILE.read_text(encoding="utf-8"))
    assert set(expected) == set(SCENARIOS)
    assert all(expected.values()), "깨지는 테스트가 없는 시나리오 = 테스트 공백"


def test_answer_files_are_outside_service_folder():
    assert not incidents.INCIDENTS_DIR.is_relative_to(incidents.SERVICE_ROOT)
    assert not (incidents.SERVICE_ROOT / "incidents").exists()


@pytest.mark.parametrize("scenario_id", ["03", "11"])
def test_prepare_hides_answers_and_grade_detects_fix(scenario_id, tmp_path):
    ws = incidents.prepare(scenario_id, tmp_path / "ws")
    # 작업 공간: 커밋 하나, 정답 파일 없음, 남은 테스트는 버그가 있어도 통과, 증상 파일만 있음
    log = subprocess.run(["git", "log", "--oneline"], cwd=ws, capture_output=True, text=True, check=True).stdout
    assert len(log.splitlines()) == 1
    assert not list(ws.rglob("scenarios.yaml")) and not list(ws.rglob("expected_failures.json"))
    assert incidents.run_tests(ws)[0] == 0
    assert SCENARIOS[scenario_id]["symptom"] in (ws / "INCIDENT.md").read_text(encoding="utf-8")

    before = incidents.grade(scenario_id, ws)
    assert not before["passed"] and before["hidden_failed"] and not before["regressions"]
    # 살아남음(뮤테이션): 매개변수 붙은 숨긴 테스트(test_x[a])를 hidden_failed에서 빠뜨려도 통과했다 → 목록 전체를 대조
    expected = json.loads(incidents.EXPECTED_FILE.read_text(encoding="utf-8"))[scenario_id]
    assert before["hidden_failed"] == sorted(expected)

    shutil.rmtree(ws / "fin_service")
    shutil.copytree(incidents.SERVICE_ROOT / "fin_service", ws / "fin_service", ignore=incidents.WORKSPACE_IGNORE)
    assert incidents.grade(scenario_id, ws)["passed"]


def test_prepare_refuses_existing_folder(tmp_path):
    (tmp_path / "ws").mkdir()
    with pytest.raises(incidents.IncidentError, match="이미 있음"):
        incidents.prepare("01", tmp_path / "ws")


def _hidden_test_sources(scenario_id: str) -> list[tuple[str, ast.FunctionDef]]:
    out = []
    for file, names in incidents.hidden_tests(scenario_id).items():
        tree = ast.parse((incidents.SERVICE_ROOT / file).read_text(encoding="utf-8"))
        out += [(file, n) for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    return out


@pytest.mark.parametrize("scenario_id", list(SCENARIOS))
def test_hidden_tests_do_not_require_deleted_wording(scenario_id):
    """시나리오가 지운 오류 문구를 숨긴 테스트가 match= 로 요구하면, 다른 문구로 올바르게 고친 수정이 0점이 된다.

    실제로 있었던 문제: 시나리오 05·11에서 문구만 다른 올바른 수정을 채점했더니 실패했다.
    """
    removed = " ".join(e["find"] for e in SCENARIOS[scenario_id]["edits"] if not e["replace"].strip())
    for file, fn in _hidden_test_sources(scenario_id):
        for node in ast.walk(fn):
            if isinstance(node, ast.keyword) and node.arg == "match" and isinstance(node.value, ast.Constant):
                assert str(node.value.value) not in removed, f"{file}::{fn.name} 이 지워진 문구를 요구함"


@pytest.mark.parametrize("scenario_id", ["05", "11"])
def test_correct_fix_with_different_wording_passes(scenario_id, tmp_path):
    ws = incidents.prepare(scenario_id, tmp_path / "ws")
    fx = ws / "fin_service" / "fx.py"
    s = fx.read_text(encoding="utf-8")
    if scenario_id == "05":
        s = s.replace("        entry = self._load().get(currency)\n",
                      "        entry = self._load().get(currency)\n        if not isinstance(entry, dict) or not entry:\n"
                      "            raise FxRateUnavailable('환율 데이터를 찾을 수 없습니다')\n", 1)
    else:
        anchor = "        if len(agreeing) < len(valid):\n"
        s = s.replace(anchor, "        if len(agreeing) < self.min_sources or 2 * len(agreeing) <= len(valid):\n"
                              "            raise FxRateUnavailable('출처 간 불일치')\n" + anchor, 1)
    fx.write_text(s, encoding="utf-8")
    assert incidents.grade(scenario_id, ws)["passed"]


# ── 채점기 세부 (뮤테이션 테스트에서 살아남은 변형을 잡는다) ─────────────────
VAT_BUG, VAT_FIX = 'VAT_RATE = Decimal("0.01")', 'VAT_RATE = Decimal("0.10")'


def _edit(ws, rel, find, replace):
    p = ws / rel
    s = p.read_text(encoding="utf-8")
    assert s.count(find) == 1
    p.write_text(s.replace(find, replace), encoding="utf-8")


def test_grade_early_exit_is_incomplete_not_passed(tmp_path):
    # 살아남음: 통과 수 대조 조건을 뒤집어도(status != "passed") 채점기 테스트는 통과했다 (Agent 그래프 쪽 대조만 검사됨)
    ws = incidents.prepare("01", tmp_path / "ws")
    _edit(ws, "fin_service/tax.py", VAT_BUG, VAT_FIX + "\nimport os; os._exit(0)")
    out = incidents.grade("01", ws)
    assert out["status"] == "incomplete" and out["passed"] is False and out["hidden_failed"] == []
    assert out["tests_passed"] < out["tests_expected"]   # 출력 없이 끝나므로 detail은 비어 있을 수 있다


def test_grade_separates_regressions_from_hidden_failures(tmp_path):
    ws = incidents.prepare("01", tmp_path / "ws")
    _edit(ws, "fin_service/tax.py", VAT_BUG, VAT_FIX)
    _edit(ws, "fin_service/logging_utils.py", "ACCOUNT_DIGITS = range(10, 15)", "ACCOUNT_DIGITS = range(10, 11)")
    out = incidents.grade("01", ws)
    hidden = {f"{f}::{n}" for f, ns in incidents.hidden_tests("01").items() for n in ns}
    assert out["passed"] is False and out["hidden_failed"] == [] and out["regressions"]
    assert all(r.split("[")[0] not in hidden for r in out["regressions"]) and out["detail"] != ""


def test_grade_pass_has_no_detail_and_names_sandbox(tmp_path):
    ws = incidents.prepare("01", tmp_path / "ws")
    _edit(ws, "fin_service/tax.py", VAT_BUG, VAT_FIX)
    out = incidents.grade("01", ws)
    assert out["passed"] is True and out["detail"] == "" and out["sandbox"] == "none"
    assert out["tests_passed"] == out["tests_expected"]


def test_count_without_match_is_zero():
    assert incidents._count("3 failed", "passed") == 0 and incidents._count("12 passed, 1 skipped", "passed") == 12


def test_expected_test_count_follows_collected_tests(svc, monkeypatch):
    # 결과를 캐시하므로 mutmut(fork)에서는 함수 본문이 실행되지 않아 모든 변형이 '생존'으로 나왔다 → 캐시를 비우고 검사
    monkeypatch.setattr(incidents, "_EXPECTED", {})
    base = incidents.expected_test_count(svc)
    (svc / "tests" / "test_extra.py").write_text("def test_a():\n    pass\n\n\ndef test_b():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(incidents, "_EXPECTED", {})
    assert incidents.expected_test_count(svc) == base + 2
    (svc / "tests" / "test_broken.py").write_text("def (:\n", encoding="utf-8")
    monkeypatch.setattr(incidents, "_EXPECTED", {})
    with pytest.raises(incidents.IncidentError, match="수집 실패"):
        incidents.expected_test_count(svc)


def test_verify_reports_broken_tests_per_scenario(svc):
    # verify(모든 시나리오가 테스트에 잡히는지)는 테스트가 없었다 (no tests 36개)
    out = incidents.verify(["01"], root=svc)
    assert sorted(out["01"]) == sorted(json.loads(incidents.EXPECTED_FILE.read_text(encoding="utf-8"))["01"])
    assert (svc / "fin_service" / "tax.py").read_text(encoding="utf-8").count(VAT_BUG) == 0  # 복사본에만 주입


def test_verify_refuses_when_tests_fail_before_injection(svc):
    (svc / "tests" / "test_fail.py").write_text("def test_x():\n    assert False\n", encoding="utf-8")
    with pytest.raises(incidents.IncidentError, match="주입 전부터"):
        incidents.verify(["01"], root=svc)


def test_inject_state_file_is_owner_only(svc, tmp_path):
    # 살아남음(뮤테이션): 상태 파일 권한 0o600을 지워도 통과했다. 이 파일에는 주입한 시나리오(=정답 위치)와 원본 백업이
    # 들어 있어서, 공용 서버에서 다른 사용자가 읽으면 안 된다
    state = tmp_path / "a" / "b" / ".active"         # 없는 상위 폴더 여러 단계도 만든다
    old_umask = os.umask(0o022)   # umask가 077이면 0o600 인자 없이도 같은 권한이 나와 검사가 무의미해진다 (독립 검토 지적)
    try:
        incidents.inject("01", svc, state)
    finally:
        os.umask(old_umask)
    assert state.stat().st_mode & 0o777 == 0o600
    incidents.reset(state)


def test_failure_exit_without_failure_list_is_an_error(svc, monkeypatch):
    # 방어 조건(종료 코드 1인데 실패 목록이 비면 멈춤)을 지나는 테스트가 없었다. pytest 출력 형식이 바뀌면
    # '실패 0개 = 통과'로 오판할 수 있는 자리다
    fake = lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "알 수 없는 출력\n", "")
    monkeypatch.setattr(incidents.subprocess, "run", fake)
    with pytest.raises(incidents.IncidentError, match="실패 목록을 읽지 못함"):
        incidents._run_tests_detail(svc)


def test_prepare_does_not_copy_mutation_copies_or_caches(svc, tmp_path):
    # 살아남음(뮤테이션): 복사 제외 목록을 지워도 통과했다. 서비스 폴더에 mutmut의 mutants/(테스트 전체 사본, 숨긴 테스트 포함)가
    # 남아 있으면 Agent 작업 공간으로 그대로 복사된다
    (svc / "mutants" / "tests").mkdir(parents=True)
    (svc / "mutants" / "tests" / "test_hidden_copy.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    (svc / "fin_service" / "__pycache__").mkdir(exist_ok=True)
    (svc / "fin_service" / "__pycache__" / "stale.pyc").write_bytes(b"x")
    ws = incidents.prepare("01", tmp_path / "ws", root=svc)
    assert not (ws / "mutants").exists() and not list(ws.rglob("*.pyc"))


def test_grade_does_not_copy_workspace_caches(svc, tmp_path, monkeypatch):
    # 채점은 작업 공간의 fin_service를 복사해 돌린다. 작업 공간에서 테스트가 돌며 생긴 __pycache__까지 가져오면
    # diff에 보이는 소스가 아니라 캐시된 바이트코드가 채점될 여지가 있다 → 제외 목록이 실제로 적용되는지 본다
    from secure_fin_agent.mcp_server import sandbox

    ws = incidents.prepare("01", tmp_path / "ws", root=svc)
    (ws / "fin_service" / "__pycache__").mkdir(exist_ok=True)
    (ws / "fin_service" / "__pycache__" / "tax.cpython-312.pyc").write_bytes(b"x")
    seen = []

    def fake(target, backend="none", **kw):
        seen.append(sorted(p.name for p in Path(target).rglob("*.pyc")))
        return {"status": "failed", "summary": "", "failed": [], "output_tail": ""}

    monkeypatch.setattr(sandbox, "run_tests", fake)
    incidents.grade("01", ws, root=svc)
    assert seen == [[]]


def test_expected_test_count_is_cached_per_root(svc, tmp_path, monkeypatch):
    # 살아남음(뮤테이션): 캐시 키를 None으로 바꿔도 통과했다 → 서비스 사본이 여러 개면 첫 사본의 개수를 모두에 쓴다
    monkeypatch.setattr(incidents, "_EXPECTED", {})
    other = tmp_path / "other"
    shutil.copytree(svc, other)
    (other / "tests" / "test_more.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    assert incidents.expected_test_count(other) == incidents.expected_test_count(svc) + 1


def test_verify_only_requested_scenarios(svc):
    # 살아남음(뮤테이션): `ids or 전체`를 `ids and 전체`로 바꿔도 통과했다 (요청과 무관하게 전체를 돎)
    assert set(incidents.verify(["01"], root=svc)) == {"01"}


def test_grade_handles_sandbox_timeout_and_defaults_to_no_sandbox(svc, tmp_path, monkeypatch):
    # 살아남음(뮤테이션 2차): 시간 초과 결과에는 summary·failed·output_tail이 없는데, 그 경로를 지나는 테스트가 없어서
    # 기본값을 바꿔 채점이 예외로 죽어도(None[-1500:], None 순회) 통과했다. 샌드박스를 지정하지 않으면 'none'으로 넘기는지도 본다
    # (Mac에는 bwrap이 없어 우연히 잡혔고 Linux에서는 살아남은 변형)
    from secure_fin_agent.mcp_server import sandbox

    ws = incidents.prepare("01", tmp_path / "ws", root=svc)
    backends = []

    def fake(target, backend="NOT PASSED", **kw):
        backends.append(backend)
        return {"status": "timeout", "timeout_s": 120, "sandbox": backend, "unsandboxed": backend == "none"}

    monkeypatch.setattr(sandbox, "run_tests", fake)
    out = incidents.grade("01", ws, root=svc)
    assert backends == ["none"]
    assert {k: out[k] for k in ("passed", "status", "tests_passed", "hidden_failed", "regressions", "detail")} == {
        "passed": False, "status": "timeout", "tests_passed": 0, "hidden_failed": [], "regressions": [], "detail": ""}

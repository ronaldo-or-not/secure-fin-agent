"""장애 주입·평가 도구 자체의 회귀 테스트. 저장소의 서비스 코드는 건드리지 않고 임시 복사본에서만 돈다.

과거 버그
- 복구를 "바뀐 문자열을 다시 찾아 되돌리기"로 했더니, 코드를 삭제하는 시나리오(replace="")는 복구에 실패했다.
- 테스트 결과에서 'FAILED' 줄만 세서, 수집 오류로 테스트가 아예 안 돌아도 '깨진 테스트 0개'로 보였다.
- 일부 시나리오만 verify하면 나머지 시나리오의 채점 정답이 지워졌다.
- 이 테스트 자체가 저장소의 실제 서비스 코드를 바꿨다가 되돌리는 방식이었다 (중간에 죽으면 코드가 버그 상태로 남음).
"""
import ast
import json
import shutil
import subprocess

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

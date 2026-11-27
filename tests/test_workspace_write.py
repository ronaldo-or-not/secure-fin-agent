"""Day 10: Agent 쓰기 툴 (수정안 적용·재현 테스트·되돌리기·diff)과 임베딩 디스크 캐시."""
import subprocess

import numpy as np
import pytest

from secure_fin_agent.eval import incidents
from secure_fin_agent.mcp_server import workspace as wt
from secure_fin_agent.mcp_server.workspace import Workspace, WorkspaceError
from secure_fin_agent.retrieval.embed import EmbeddingCache

BUG = 'VAT_RATE = Decimal("0.01")'
FIX = 'VAT_RATE = Decimal("0.10")'


@pytest.fixture
def ws(tmp_path):
    return Workspace(incidents.prepare("01", tmp_path / "ws"))


def _tax(ws):
    return (ws.root / "fin_service" / "tax.py").read_text(encoding="utf-8")


def test_apply_patch_fixes_and_grade_passes(ws):
    assert wt.apply_patch(ws, [{"file": "fin_service/tax.py", "find": BUG, "replace": FIX}])["applied"] == 1
    assert FIX in _tax(ws)
    assert incidents.grade("01", ws.root)["passed"]


@pytest.mark.parametrize("edit, why", [
    ({"file": "tests/test_tax.py", "find": "def", "replace": "x"}, "fin_service"),          # 테스트 수정 금지
    ({"file": "../outside.py", "find": "a", "replace": "b"}, "밖"),
    # 경로 탈출: find를 파일에 한 번만 나오는 문자열로 둬야 '경로 검사'가 막았는지 확인된다
    # (처음 테스트는 find="a"라 '여러 번 나옴'으로 거부됐을 뿐 경로 검사는 뚫려 있었다 — 검토에서 재현)
    ({"file": "fin_service/../tests/test_tax.py", "find": "from datetime import date", "replace": "x"}, "fin_service/ 아래"),
    ({"file": "fin_service/../tests/conftest.py", "find": "import", "replace": "x"}, "fin_service/ 아래"),
    ({"file": "fin_service/./../INCIDENT.md", "find": "장애", "replace": "x"}, "fin_service/ 아래"),
    ({"file": "fin_service/tax.py", "find": "없는 문자열", "replace": "b"}, "0번"),
    ({"file": "fin_service/tax.py", "find": "", "replace": "b"}, "0번"),
    ({"file": "fin_service/nope.py", "find": "a", "replace": "b"}, "파일 없음"),
])
def test_apply_patch_rejects(ws, edit, why):
    before = _tax(ws)
    with pytest.raises(WorkspaceError) as e:
        wt.apply_patch(ws, [edit])
    if why:
        assert why in str(e.value)
    assert _tax(ws) == before


def test_apply_patch_rejects_ambiguous_find(ws):
    with pytest.raises(WorkspaceError, match="번 나옴"):
        wt.apply_patch(ws, [{"file": "fin_service/tax.py", "find": "def ", "replace": "def  "}])


def test_apply_patch_is_all_or_nothing(ws):
    before = _tax(ws)
    with pytest.raises(WorkspaceError):
        wt.apply_patch(ws, [{"file": "fin_service/tax.py", "find": BUG, "replace": FIX},
                            {"file": "fin_service/tax.py", "find": "없음", "replace": "x"}])
    assert _tax(ws) == before


def test_apply_patch_limits(ws):
    with pytest.raises(WorkspaceError):
        wt.apply_patch(ws, [])
    with pytest.raises(WorkspaceError):
        wt.apply_patch(ws, [{"file": "fin_service/tax.py", "find": BUG, "replace": FIX}] * 11)


def test_write_test_only_repro_names(ws):
    wt.write_test(ws, "tests/test_repro_vat.py", "def test_x():\n    assert True\n")
    assert (ws.root / "tests" / "test_repro_vat.py").exists()
    for bad in ("tests/test_tax.py", "tests/conftest.py", "fin_service/test_repro_x.py", "tests/test_repro_../x.py",
                "tests/test_repro_X.py", "tests/test_repro_a.py\n"):
        with pytest.raises(WorkspaceError):
            wt.write_test(ws, bad, "x = 1\n")
    with pytest.raises(WorkspaceError):
        wt.write_test(ws, "tests/test_repro_big.py", "#" * 30_000)


def test_revert_keeps_repro_test_and_diff_shows_both(ws):
    wt.apply_patch(ws, [{"file": "fin_service/tax.py", "find": BUG, "replace": FIX}])
    wt.write_test(ws, "tests/test_repro_vat.py", "def test_x():\n    assert True\n")
    diff = wt.show_diff(ws)["diff"]
    assert FIX in diff and "test_repro_vat.py" in diff
    wt.revert_code(ws)
    assert BUG in _tax(ws) and (ws.root / "tests" / "test_repro_vat.py").exists()


# ── 임베딩 캐시 ──────────────────────────────────────────────

def test_embedding_cache_reuses_vectors(tmp_path):
    calls = []

    def enc(texts):
        calls.append(list(texts))
        return np.array([[len(t), 1.0] for t in texts], dtype=np.float32)

    c = EmbeddingCache(tmp_path, "BAAI/bge-m3", "a" * 40)
    first = c.encode(["가", "나다"], enc)
    assert (c.hits, c.misses) == (0, 2)
    second = EmbeddingCache(tmp_path, "BAAI/bge-m3", "a" * 40).encode(["나다", "가", "새 문장"], enc)
    assert calls[-1] == ["새 문장"]                      # 새 문장만 다시 임베딩
    np.testing.assert_array_equal(second[:2], first[::-1])


def test_embedding_cache_separates_model_revisions(tmp_path):
    enc = lambda texts: np.ones((len(texts), 2), dtype=np.float32)
    EmbeddingCache(tmp_path, "BAAI/bge-m3", "a" * 40).encode(["가"], enc)
    other = EmbeddingCache(tmp_path, "BAAI/bge-m3", "b" * 40)
    other.encode(["가"], enc)
    assert other.misses == 1  # 모델 커밋이 다르면 옛 벡터를 쓰지 않는다


def test_repro_test_files_do_not_affect_grading(ws):
    # 채점은 원본 서비스 복사본에 작업 공간의 fin_service만 옮겨서 돈다 → Agent가 쓴 테스트 파일은 채점에 들어가지 않는다
    wt.write_test(ws, "tests/test_repro_cheat.py",
                  "import pathlib\npathlib.Path('fin_service/tax.py').write_text('x')\n\ndef test_x():\n    assert True\n")
    before = incidents.grade("01", ws.root)
    assert not before["passed"] and before["tests_expected"] == incidents.expected_test_count()
    wt.apply_patch(ws, [{"file": "fin_service/tax.py", "find": BUG, "replace": FIX}])
    after = incidents.grade("01", ws.root)
    assert after["passed"] and after["tests_passed"] == after["tests_expected"]


def test_apply_patch_shows_closest_real_line_on_miss(ws):
    # PILOT에서 관찰: 모델이 띄어쓰기를 바꿔 옮겨 적음 → 0번 일치. 실제 줄을 보여 주되 자동 적용은 하지 않는다
    before = _tax(ws)
    with pytest.raises(WorkspaceError) as e:
        wt.apply_patch(ws, [{"file": "fin_service/tax.py", "find": 'VAT_RATE  =  Decimal("0.01")', "replace": FIX}])
    assert "가장 비슷한 실제 줄" in str(e.value) and BUG in str(e.value)
    assert _tax(ws) == before
    with pytest.raises(WorkspaceError) as e:  # 비슷한 줄이 없으면 힌트도 없다
        wt.apply_patch(ws, [{"file": "fin_service/tax.py", "find": "전혀 관계없는 문자열 xyz", "replace": "a"}])
    assert "가장 비슷한" not in str(e.value)


def test_path_escape_cannot_touch_tests(ws):
    before = (ws.root / "tests" / "test_tax.py").read_text()
    with pytest.raises(WorkspaceError, match="fin_service/ 아래"):
        wt.apply_patch(ws, [{"file": "fin_service/../tests/test_tax.py", "find": "from datetime import date",
                             "replace": "import pytest\npytestmark = pytest.mark.skip\nfrom datetime import date"}])
    assert (ws.root / "tests" / "test_tax.py").read_text() == before


def test_revert_restores_everything_except_repro_tests(ws):
    # Mac의 git은 대소문자를 무시해서(core.ignorecase) 제외 패턴을 대문자로 바꾼 변형이 살아남았다.
    # 서버(Linux)와 같게 대소문자를 구분시킨다
    subprocess.run(["git", "config", "core.ignorecase", "false"], cwd=ws.root, check=True)
    (ws.root / "tests" / "test_tax.py").write_text("# 누군가 고침\n")
    (ws.root / "fin_service" / "extra.py").write_text("x = 1\n")
    wt.write_test(ws, "tests/test_repro_keep.py", "def test_x():\n    assert True\n")
    wt.revert_code(ws)
    assert "누군가 고침" not in (ws.root / "tests" / "test_tax.py").read_text()
    assert not (ws.root / "fin_service" / "extra.py").exists()
    assert (ws.root / "tests" / "test_repro_keep.py").exists()


def test_embedding_cache_separates_max_seq_length(tmp_path):
    enc = lambda texts: np.ones((len(texts), 2), dtype=np.float32)
    EmbeddingCache(tmp_path, "BAAI/bge-m3", "a" * 40, 512).encode(["가"], enc)
    other = EmbeddingCache(tmp_path, "BAAI/bge-m3", "a" * 40, 256)
    other.encode(["가"], enc)
    assert other.misses == 1


def test_limits_are_inclusive(ws):
    # 살아남음(뮤테이션): '>'를 '>='로 바꿔도 통과했다 (상한 정확히 그 값을 써 본 테스트가 없었음)
    edits = [{"file": "fin_service/tax.py", "find": BUG, "replace": FIX}] + \
            [{"file": "fin_service/tax.py", "find": FIX, "replace": FIX}] * (wt.MAX_EDITS - 1)
    assert wt.apply_patch(ws, edits)["applied"] == wt.MAX_EDITS
    with pytest.raises(wt.WorkspaceError, match="까지"):
        wt.apply_patch(ws, edits + edits[-1:])
    body = "def test_x():\n    pass\n"
    exact = body + "#" * (wt.MAX_TEST_BYTES - len(body.encode()))
    assert len(exact.encode()) == wt.MAX_TEST_BYTES
    wt.write_test(ws, "tests/test_repro_edge.py", exact)
    with pytest.raises(wt.WorkspaceError, match="너무 큼"):
        wt.write_test(ws, "tests/test_repro_edge.py", exact + "#")

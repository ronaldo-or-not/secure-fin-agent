"""Agent 읽기 툴(read_code·find_references)과 수정안 힌트의 세부 동작.

뮤테이션 테스트(Day 10 늦은 검토)에서 살아남은 변형을 잡으려고 만들었다. 예: 읽기 범위 끝 줄을 빼도,
400줄 상한을 없애도, 정의/사용 구분을 지워도 기존 테스트가 통과했다.
서비스 전체를 복사하지 않는 작은 작업 공간으로 돈다.
"""
import pytest

from secure_fin_agent.mcp_server import workspace as wt
from secure_fin_agent.mcp_server.workspace import MAX_FILE_BYTES, Workspace, WorkspaceError


@pytest.fixture
def ws(tmp_path):
    svc = tmp_path / "fin_service"
    svc.mkdir()
    (svc / "big.py").write_text("".join(f"x{n} = {n}\n" for n in range(1, 1001)), encoding="utf-8")
    (svc / "small.py").write_text(
        "import os\nfrom decimal import Decimal as D\n\n\nclass A:\n    def m(self):\n        total = 1\n"
        "        return total\n\n\ndef after():\n    return A().m()\n", encoding="utf-8")
    return Workspace(tmp_path)


def _lines(out):
    return out["text"].splitlines()


# ── read_code: 요청한 범위를 정확히 ─────────────────────────────

def test_read_code_returns_exact_requested_range(ws):
    out = ws.read_code("fin_service/big.py", start=5, end=7)
    assert (out["start"], out["end"]) == (5, 7)
    assert _lines(out) == ["   5 x5 = 5", "   6 x6 = 6", "   7 x7 = 7"]   # 끝 줄 포함, 줄 번호 정확
    assert out["truncated"] is True and out["total_lines"] == 1000


def test_read_code_default_starts_at_first_line_and_caps_at_400(ws):
    out = ws.read_code("fin_service/big.py")
    assert (out["start"], out["end"]) == (1, 400)
    assert _lines(out)[0] == "   1 x1 = 1" and _lines(out)[-1] == " 400 x400 = 400"
    assert ws.read_code("fin_service/big.py", start=0)["start"] == 1


def test_read_code_whole_small_file_is_not_truncated(ws):
    out = ws.read_code("fin_service/small.py")
    assert out["truncated"] is False and out["end"] == out["total_lines"] == 12


def test_read_code_symbol_is_not_marked_truncated(ws):
    out = ws.read_code("fin_service/small.py", symbol="A.m")
    assert (out["start"], out["end"]) == (6, 8) and out["truncated"] is False


def test_read_code_size_limit_boundary(ws):
    f = ws.root / "fin_service" / "edge.py"
    f.write_text("#" * (MAX_FILE_BYTES - 1) + "\n", encoding="utf-8")   # 정확히 상한 크기는 허용
    assert ws.read_code("fin_service/edge.py")["total_lines"] == 1
    f.write_text("#" * MAX_FILE_BYTES + "\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="너무 큼"):
        ws.read_code("fin_service/edge.py")


# ── find_references: 종류·줄·코드 ───────────────────────────────

def test_find_references_kinds_lines_and_code(ws):
    hits = ws.find_references("pkg.A.total")["results"]   # 마지막 이름으로 찾는다
    assert [(h["line"], h["kind"], h["code"]) for h in hits] == [
        (7, "definition", "total = 1"), (8, "use", "return total")]
    imports = ws.find_references("D")["results"]
    assert [(h["line"], h["kind"]) for h in imports] == [(2, "import")]


def test_find_references_skips_hidden_dirs_and_reports_parse_errors_without_stopping(ws):
    hidden = ws.root / ".venv"
    hidden.mkdir()
    (hidden / "a.py").write_text("total = 2\n", encoding="utf-8")      # 정렬상 먼저 나온다
    (ws.root / "fin_service" / "a_bad.py").write_text("def (:\n", encoding="utf-8")
    hits = ws.find_references("total")["results"]
    assert {h["path"] for h in hits} == {"fin_service/a_bad.py", "fin_service/small.py"}
    bad = next(h for h in hits if h["path"] == "fin_service/a_bad.py")
    assert (bad["line"], bad["kind"]) == (0, "parse_error")


def test_find_references_truncation_flag(ws):
    out = ws.find_references("total", max_results=2)
    assert out["count"] == 2 and out["truncated"] is False
    assert ws.find_references("total", max_results=1)["truncated"] is True


# ── 수정안 힌트: 가장 비슷한 실제 줄과 그 줄 번호 ─────────────────────

TEXT = ("a = 1\n"
        "result = compute_total(amount, rate, fee, discount, currency, rounding_mode, region_code, flags)\n"
        "VAT_RATE = Decimal(\"0.01\")  # 부가가치세율, 아주 긴 주석이 붙어서 줄 전체 비교로는 비율이 낮아진다\n")


def test_hint_points_to_real_line_with_its_number():
    hint = wt._closest_line(TEXT, 'VAT_RATE  =  Decimal("0.01")  # 다른 주석')   # 띄어쓰기·주석만 다름
    assert "(3행)" in hint and 'VAT_RATE = Decimal("0.01")' in hint


def test_hint_finds_fragment_inside_long_line():
    # 줄 일부만 옮겨 적은 경우: 비율은 낮지만 공백을 지우면 포함된다
    assert "(2행)" in wt._closest_line(TEXT, "fee,  discount")


def test_hint_for_typo_uses_similarity():
    assert "(1행)" in wt._closest_line("a = 1\nzzz\n", "a = 2")


def test_no_hint_for_unrelated_text():
    assert wt._closest_line(TEXT, "전혀 관계없는 문자열 qqq") == ""
    assert wt._closest_line(TEXT, "   \n") == ""


def test_remove_missing_repro_test_is_not_an_error(ws):
    (ws.root / "tests").mkdir()
    assert wt.remove_test(ws, "tests/test_repro_none.py") == {"removed": "tests/test_repro_none.py"}


@pytest.mark.parametrize("rel", ["fin_service/.secret.py", ".git/notes.txt", ".venv/x.py"])
def test_hidden_files_are_refused_even_when_they_exist(ws, rel):
    # 살아남음(뮤테이션): 숨김 경로 검사를 무력화해도 통과했다. 기존 테스트의 '.git/config'는 확장자 검사에서,
    # 'fin_service/.hidden'은 '파일 없음'에서 먼저 막혀서, 숨김 검사 자체는 한 번도 실행되지 않았다
    f = ws.root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("KEY = 'leak'\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="숨김"):
        ws.read_code(rel)


def test_non_utf8_file_is_read_with_replacement(ws):
    # 살아남음(뮤테이션): errors="replace"를 바꿔도 통과 (UTF-8이 아닌 파일을 읽어 본 테스트가 없었음)
    (ws.root / "fin_service" / "legacy.py").write_bytes("# 원\n".encode("cp949") + b"x = 1\n")
    out = ws.read_code("fin_service/legacy.py")
    assert out["total_lines"] == 2 and "x = 1" in out["text"]

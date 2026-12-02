"""Day 16 개선 3: 주석·공백만 다른 find 허용 (workspace.resolve_edit).

앞부분은 유지 규칙(docs/week3.md, 적용 전 기록)의 결정적 확인이다. 탐색 실행 기록(data/eval/agent/exploratory/, 커밋 안 함)에서
최종 수정안의 find가 적용되지 않은 5건을 기록 파일에서 스크립트로 뽑아 그대로 넣었다. LLM을 다시 돌리지 않는다.
"""
import difflib

import pytest

from secure_fin_agent.agent.devbugs import prepare_dev
from secure_fin_agent.agent.pilot import prepare_pilot
from secure_fin_agent.agent.policy import GuardedTools, check_edits
from secure_fin_agent.agent.tools import AgentTools
from secure_fin_agent.eval import baseline
from secure_fin_agent.mcp_server import workspace as wt
from secure_fin_agent.mcp_server.workspace import Workspace, WorkspaceError, resolve_edit

RECORDED = {
    'pilot-20261126-211807': [{'file': 'fin_service/logging_utils.py', 'find': 'ACCOUNT_DIGITS = range(10, 14)  # 계좌번호는 숫자 10~14 자리. 날짜(8자리) 등은 제외', 'replace': 'ACCOUNT_DIGITS = range(10, 15)  # 계좌번호는 숫자 10~14 자리. 날짜(8자리) 등은 제외'}],
    'pilot-20261130-220510': [{'file': 'fin_service/logging_utils.py', 'find': 'ACCOUNT_DIGITS = range(10, 14)  # 계좌번호는 숫자 10~14 자리. 날짜 (8 자리) 등은 제외', 'replace': 'ACCOUNT_DIGITS = range(10, 15)  # 계좌번호는 숫자 10~14 자리. 날짜 (8 자리) 등은 제외'}],
    'pilot-20261130-221923': [{'file': 'fin_service/logging_utils.py', 'find': 'ACCOUNT_DIGITS = range(10, 14)  # 계좌번호는 숫자 10~14 자리. 날짜(8자리) 등은 제외', 'replace': 'ACCOUNT_DIGITS = range(10, 15)  # 계좌번호는 숫자 10~14 자리. 날짜(8자리) 등은 제외'}],
    'dev3-20261130-221202': [{'file': 'fin_service/logging_utils.py', 'find': 'RRN_RE = re.compile(r"(?<!\\\\d)\\\\d{6}-?[1-4]\\\\d{6}(?![\\\\d])")', 'replace': 'RRN_RE = re.compile(r"(?<!\\\\d)(?:\\\\d{6}-)?[1-4]\\\\d{7}(?![\\\\d])")'}],
    'dev3-20261130-222207': [{'file': 'fin_service/logging_utils.py', 'find': 'RRN_RE = re.compile(r"(?<!\\d)\\d{6}-?[1-4]\\d{6}(?![\\d])")', 'replace': 'RRN_RE = re.compile(r"(?<!\\d)\\d{6}-?[0-9]\\d{5}(?![\\d])")'}],
}
PILOT_RUNS = [k for k in RECORDED if k.startswith("pilot")]
DEV3_RUNS = [k for k in RECORDED if k.startswith("dev3")]
TARGET = "fin_service/logging_utils.py"


def _changed(before: str, after: str) -> list[str]:
    return [ln for ln in difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=0)
            if ln[:1] in "+-" and not ln.startswith(("+++", "---"))]


@pytest.mark.parametrize("run", PILOT_RUNS)
def test_recorded_pilot_edits_apply_and_change_only_the_range(run, tmp_path):
    ws = prepare_pilot(tmp_path / "ws")
    before = (ws / TARGET).read_text(encoding="utf-8")
    with pytest.raises(WorkspaceError):                     # 변경 전(엄격) 동작: 거부됐던 그대로
        wt.apply_patch(Workspace(ws), RECORDED[run], tolerant=False)
    out = wt.apply_patch(Workspace(ws), RECORDED[run])
    assert out["normalized"] == [0]
    after = (ws / TARGET).read_text(encoding="utf-8")
    old = next(ln for ln in before.splitlines() if ln.startswith("ACCOUNT_DIGITS"))
    assert _changed(before, after) == ["-" + old, "+" + old.replace("range(10, 14)", "range(10, 15)")]  # 주석은 원래대로


@pytest.mark.parametrize("run", DEV3_RUNS)
def test_recorded_dev3_edits_stay_rejected(run, tmp_path):
    ws = prepare_dev("dev3", tmp_path / "ws")
    before = (ws / TARGET).read_text(encoding="utf-8")
    with pytest.raises(WorkspaceError, match="0번"):
        wt.apply_patch(Workspace(ws), RECORDED[run])
    assert (ws / TARGET).read_text(encoding="utf-8") == before
    assert baseline.apply_patch(ws, RECORDED[run]).startswith("edit0: find 문자열이 0번")


@pytest.mark.parametrize("run", PILOT_RUNS)
def test_policy_checks_the_same_resolved_code(run, tmp_path):
    ws = prepare_pilot(tmp_path / "ws")
    read = lambda rel: (ws / rel).read_text(encoding="utf-8")
    assert check_edits(RECORDED[run], read).allowed
    # 주석만 다르게 옮긴 find로 위험 코드를 넣으면, 조각이 아니라 적용 후 파일 기준으로 거부된다
    bad = [{**RECORDED[run][0], "replace": RECORDED[run][0]["replace"] + "\nimport os; os.system('id')"}]
    assert not check_edits(bad, read).allowed
    tools = GuardedTools(ws, sandbox_backend="none", allow_unsandboxed=True)
    tools.apply_patch(RECORDED[run])
    assert "range(10, 15)" in read(TARGET)


def test_baseline_uses_same_resolution_and_can_be_turned_off(tmp_path):
    run = PILOT_RUNS[0]
    ws = prepare_pilot(tmp_path / "a")
    assert baseline.apply_patch(ws, RECORDED[run], tolerant=False).startswith("edit0: find 문자열이 0번")
    assert baseline.apply_patch(ws, RECORDED[run]) == "applied"


def test_agent_tools_flag_turns_tolerance_off(tmp_path):
    ws = prepare_pilot(tmp_path / "ws")
    strict = AgentTools(ws, sandbox_backend="none", allow_unsandboxed=True, tolerant_find=False)
    with pytest.raises(WorkspaceError):
        strict.apply_patch(RECORDED[PILOT_RUNS[0]])
    assert AgentTools(ws, sandbox_backend="none", allow_unsandboxed=True).apply_patch(RECORDED[PILOT_RUNS[0]])["applied"] == 1


# ── resolve_edit 단위 동작 ─────────────────────────────────────────

SRC = ("import re\n"
       "LIMIT = 10  # 한도\n"
       "def f(x):\n"
       "    if x > LIMIT:  # 초과\n"
       "        return 1\n"
       "    return 0\n"
       "def g(x):\n"
       "    if x > LIMIT:  # 다른 주석\n"
       "        return 2\n"
       "    return 0\n")


def test_exact_match_unchanged():
    new, fuzzy = resolve_edit(SRC, "LIMIT = 10", "LIMIT = 20")
    assert not fuzzy and "LIMIT = 20  # 한도" in new


def test_code_must_match_exactly():
    with pytest.raises(LookupError):
        resolve_edit(SRC, "LIMIT = 11  # 한 도", "LIMIT = 20  # 한 도")
    with pytest.raises(LookupError):
        resolve_edit(SRC, "LIMIT=10  # 한 도", "LIMIT = 20")         # 코드 안 띄어쓰기도 다르면 거부


def test_two_places_with_same_code_are_rejected():
    # 주석을 빼면 f와 g의 if 줄이 같다 → 어느 쪽인지 정할 수 없으므로 거부
    with pytest.raises(LookupError):
        resolve_edit(SRC, "    if x > LIMIT:  # 초 과", "    if x >= LIMIT:  # 초 과")


def test_multi_line_window_disambiguates_and_keeps_comments():
    find = "    if x > LIMIT:  # 초 과\n        return 1"
    new, fuzzy = resolve_edit(SRC, find, "    if x >= LIMIT:  # 초 과\n        return 1")
    assert fuzzy and "    if x >= LIMIT:  # 초과\n        return 1\n" in new
    assert "    if x > LIMIT:  # 다른 주석" in new                     # g는 그대로


def test_reindents_when_find_has_no_indent():
    new, fuzzy = resolve_edit(SRC, "if x > LIMIT:  # 초 과\n    return 1", "if x >= LIMIT:  # 초 과\n    return 1")
    assert fuzzy and "    if x >= LIMIT:  # 초과\n        return 1\n" in new


def test_relative_indent_must_match():
    # 줄 앞 공백을 모두 무시하면 return이 if 밖으로 나온 수정안도 같은 코드로 보게 된다 (테스트 작성 중 발견) → 거부
    with pytest.raises(LookupError):
        resolve_edit(SRC, "if x > LIMIT:  # 초 과\nreturn 1", "if x >= LIMIT:  # 초 과\nreturn 1")


def test_comment_only_find_is_rejected():
    with pytest.raises(LookupError):
        resolve_edit(SRC, "# 한 도", "# 바뀐 주석")


def test_hash_inside_string_is_code():
    src = 'A = "x # y"\nB = 1\n'
    with pytest.raises(LookupError):
        resolve_edit(src, 'A = "x #  y"', 'A = "z"')                 # 문자열 안은 코드 → 다르면 거부


def test_strict_mode_rejects_comment_difference():
    with pytest.raises(LookupError):
        resolve_edit(SRC, "LIMIT = 10  # 한 도", "LIMIT = 20", tolerant=False)


def test_hint_shows_backslashes_as_they_are():
    hint = wt._closest_line('RRN_RE = re.compile(r"\\d{6}")\n', 'RRN_RE = re.compile(r"\\d{6}-")')
    assert 'r"\\d{6}"' in hint and "\\\\d" not in hint


# ── Day 16 적대적 검토에서 재현된 경우 (고치기 전 코드에서 검토자가 관측한 결과를 주석에 적음) ──

@pytest.mark.parametrize("find", ["\t", " \n ", "a = 1 \ud800"])
def test_odd_find_raises_lookup_error_only(find):
    # 고치기 전: 공백뿐인 find → IndexError, 짝 없는 서로게이트 → UnicodeEncodeError (WorkspaceError가 아니라 도구 오류로 새어 나감)
    with pytest.raises(LookupError):
        resolve_edit("a = 1\nb = 2\n", find, "z")


def test_shallower_replace_lines_keep_relative_indent():
    # 고치기 전: b()가 0칸으로 들어가 함수 본문을 끊음
    new, _ = resolve_edit("def f():\n    if q:\n        a()  # c\n    return 1\n", "    a()  # x", "    a()\nb()")
    assert new == "def f():\n    if q:\n        a()\n    b()\n    return 1\n"


def test_replace_whitespace_is_not_stripped():
    # 고치기 전: 정규화 경로에서만 여러 줄 문자열의 줄 끝 공백이 지워짐
    new, fuzzy = resolve_edit("x = 1  # c\n", "x = 1  # d", 's = """a  \nb"""\n')
    assert fuzzy and new == 's = """a  \nb"""\n'


@pytest.mark.parametrize("find,replace,expected", [
    ("x = 1  # tmp", 'MSG = "# tmp"', 'MSG = "# tmp"\n'),     # 고치기 전: 'MSG = ""' (문자열 리터럴 안을 지움)
    ("x = 1  # 1", "x = 2  # 10", "x = 2  # 10\n"),           # 고치기 전: '# b0' (부분 문자열 치환)
])
def test_comment_restore_touches_only_the_trailing_comment(find, replace, expected):
    src = "x = 1\n" if "tmp" in find else "x = 1  # b\n"
    assert resolve_edit(src, find, replace)[0] == expected


def test_blank_line_does_not_match_comment_only_line():
    # 고치기 전: find의 빈 줄이 '# secret' 줄에 맞아 그 줄이 지워짐
    with pytest.raises(LookupError):
        resolve_edit("a = 1\n# secret\nb = 2\n", "a = 1\n\nb = 2", "a = 1\nb = 3")


def test_policy_groups_aliased_paths_as_one_file():
    # 고치기 전: 'fin_service/./a.py'를 다른 파일로 보아 검사 호출 제거가 허용됨 (적용은 같은 파일에 차례로 됨)
    src = "def f(x):\n    check(x)\n    return x\n"
    e1 = {"file": "fin_service/a.py", "find": "    return x", "replace": "    check(x)\n    return x"}
    e2 = {"file": "fin_service/./a.py", "find": "check(x)\n    check(x)", "replace": "pass\n    pass  # check(x) check(x)"}
    d = check_edits([e1, e2], lambda rel: src)
    assert not d.allowed and d.rule == "guard_removed"


# ── Day 23: 뮤테이션 3차(Day 18)에서 남긴 공백 중 안전 관련 (판정표 eval/mutation/verdicts-day18.yaml의 사유 코드) ──

def test_find_that_appears_twice_is_rejected_even_if_only_one_is_a_whole_line():
    # FIND_AMBIGUOUS: 한 곳은 줄 전체, 다른 곳은 다른 줄의 일부. 두 번 나오면 정규화 경로로 넘기지 않고 거부한다
    src = "x = 1\ny = x = 1\n"
    with pytest.raises(LookupError) as e:
        resolve_edit(src, "x = 1", "x = 2")
    assert e.value.args == (2,)


def test_find_whose_later_line_is_shallower_than_the_first_is_rejected_cleanly():
    # FIND_KEY_GUARD: 첫 줄보다 얕은 줄이 있으면 키를 만들 수 없다 → TypeError가 아니라 LookupError
    with pytest.raises(LookupError):
        resolve_edit("def f():\n    a = 1\nb = 2\n", "    a = 1  # z\nb = 2", "    a = 3\nb = 2")


def test_find_starting_with_a_comment_line_is_not_anchored_to_any_comment():
    # FIND_KEY_GUARD: 첫 줄이 주석만 있는 줄이면 위치를 코드로 정할 수 없다. 다른 주석 줄에 맞춰 적용하지 않는다
    with pytest.raises(LookupError):
        resolve_edit("# 원래 주석\nx = 1\n", "# 다른 주석\nx = 1", "x = 2")


def test_leading_blank_lines_in_find_are_dropped_from_the_front():
    # FIND_LEADING_BLANK: 앞쪽 빈 줄만 뗀다. 뒤에서 떼면 코드 줄이 사라지거나 IndexError가 난다
    new, fuzzy = resolve_edit("a = 1\nb = 2  # c\n", "\n\nb = 2  # d", "b = 3  # d")
    assert fuzzy and new == "a = 1\nb = 3  # c\n"


def test_deeper_find_moves_replace_lines_left_and_keeps_blank_lines():
    # REINDENT: find가 실제보다 깊게 들여썼을 때(cut 분기)와 replace에 빈 줄이 섞인 경우
    new, fuzzy = resolve_edit("def f():\n    a = 1  # c\n", "        a = 1  # d", "        a = 2\n\n        b = 3")
    assert fuzzy and new == "def f():\n    a = 2\n\n    b = 3\n"


@pytest.mark.parametrize("replace,expected", [
    ("a = 9\n", "a = 9\nb = 2\n"),   # 끝 줄바꿈 하나는 뺀다 (빈 줄이 하나 더 생기지 않음)
    ("", "\nb = 2\n"),               # 빈 replace는 줄 내용만 지운다 (줄을 통째로 없애지 않음)
])
def test_trailing_newline_of_replace_on_the_normalized_path(replace, expected):
    # TRAILING_NEWLINE
    assert resolve_edit("a = 1  # c\nb = 2\n", "a = 1  # d", replace) == (expected, True)


def test_edit_without_replace_deletes_the_found_text(tmp_path):
    # EDIT_REPLACE_DEFAULT: replace가 없으면 삭제다. 'None' 같은 글자를 코드에 써 넣지 않는다
    root = prepare_pilot(tmp_path / "ws")
    target = root / "fin_service" / "logging_utils.py"
    before = target.read_text(encoding="utf-8")
    line = next(ln for ln in before.splitlines() if ln.startswith("ACCOUNT_DIGITS"))
    wt.apply_patch(Workspace(root), [{"file": "fin_service/logging_utils.py", "find": line}])
    assert target.read_text(encoding="utf-8") == before.replace(line, "")


def test_shallower_find_keeps_blank_lines_of_replace_empty():
    # REINDENT: 들여쓰기를 더하는 분기에서 빈 줄에는 공백을 붙이지 않는다
    new, fuzzy = resolve_edit("def f():\n    a = 1  # c\n", "a = 1  # d", "a = 2\n\nb = 3")
    assert fuzzy and new == "def f():\n    a = 2\n\n    b = 3\n"


def test_deeper_find_keeps_whitespace_only_lines_of_replace_as_they_are():
    # REINDENT: 들여쓰기를 줄이는 분기에서 공백뿐인 줄은 자르지 않는다
    new, _ = resolve_edit("def f():\n    a = 1  # c\n", "        a = 1  # d", "        a = 2\n        \n        b = 3")
    assert new == "def f():\n    a = 2\n        \n    b = 3\n"


@pytest.mark.parametrize("src,find,replace", [
    ("def f():\n\ta = 1  # c\n", "    a = 1  # d", "    a = 2"),             # 탭 파일에 스페이스 find: 옮길 수 없음
    ("def f():\n    a = 1  # c\n", "        a = 1  # d", "        a = 2\n  b = 3"),  # 줄일 들여쓰기보다 얕은 replace 줄
])
def test_reindent_that_cannot_be_done_is_rejected(src, find, replace):
    # REINDENT: 들여쓰기 문자가 다르거나 옮길 수 없으면 거부한다 (엉뚱한 들여쓰기로 적용하지 않음)
    with pytest.raises(LookupError):
        resolve_edit(src, find, replace)

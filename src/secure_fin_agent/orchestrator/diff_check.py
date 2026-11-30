"""수정안 검사 (Day 13). 승인 요청에 붙는 최종 diff에서 위험 패턴을 찾아 경고로 표시한다.

정책 계층(agent/policy.py)은 툴 호출 하나하나를 실행 전에 거부한다. 이 검사는 결과물(diff 전체)을 사람에게 보여 줄 때
한 번 더 본다: 거부까지는 아니지만 검증자가 꼭 봐야 하는 것(raise·assert 감소, 수정 규모)과, 정책 계층이 없는 경로로
들어온 diff(다른 Agent·사람이 만든 수정안)를 위해서다. 경고는 승인을 막지 않는다. 판단은 검증자가 한다.

기존 테스트 변경·삭제는 지금 구조에서 Agent가 만들 수 없다 (workspace.py가 tests/ 수정을 거부, 재현 테스트만 새로 씀).
그래서 그 규칙은 손으로 만든 diff로 테스트한다 (tests/test_guardrails.py).
"""
from __future__ import annotations

import re

from secure_fin_agent.agent.policy import DANGEROUS, GUARD_CALL, TEST_SKIP

REPRO = re.compile(r"^tests/test_repro_[a-z0-9_]{1,40}\.py$")
CHECKS = re.compile(r"^\s*(raise|assert)\b")
MAX_CHANGED_LINES = 40


def _unquote(path: str) -> str:
    """git이 비ASCII 경로를 "b/tests/\\355..."처럼 C 문자열로 감싼 것을 푼다 (두 번째 검토: tests/로 인식 못 함)."""
    if len(path) >= 2 and path[0] == path[-1] == '"':
        try:
            return path[1:-1].encode("latin-1", "backslashreplace").decode("unicode_escape").encode("latin-1").decode("utf-8")
        except (UnicodeError, ValueError):
            return path[1:-1]
    return path


CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\x85\u2028\u2029]")


def _files(diff: str) -> dict[str, dict]:
    """unified diff → 파일별 추가·삭제 줄. 헤더(---/+++)와 본문을 @@ 기준으로 나눈다.

    처음에는 줄 앞 글자만 봐서, 삭제된 줄 내용이 '--'로 시작하면 헤더로 오인했고 공백이 든 경로는 파일로 인식하지 못했다 (Day 13 검토).
    """
    files: dict[str, dict] = {}
    cur, in_hunk, old_path = None, False, None

    def start(path: str) -> dict:
        return files.setdefault(path, {"plus": [], "minus": [], "new": False, "deleted": False, "renamed_from": None})

    # split("\n"): splitlines()는 \x0c·\x85 등에서도 줄을 나눠, 추가한 줄 안의 폼 피드로 가짜 'diff --git' 헤더를 만들 수 있었다 (두 번째 검토)
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            in_hunk, old_path = False, None
            m = re.match(r'diff --git "?a/(.+?)"? "?b/(.+?)"?$', line)
            cur = start(m.group(2)) if m else start(line)
        elif cur is None:
            continue
        elif not in_hunk:
            if line.startswith("@@"):
                in_hunk = True
            elif line.startswith("new file mode"):
                cur["new"] = True
            elif line.startswith("deleted file mode"):
                cur["deleted"] = True
            elif line.startswith("rename from "):
                old_path = line[len("rename from "):]
            elif line.startswith("rename to ") and old_path:
                cur["renamed_from"] = old_path
            elif line.startswith("+++ ") and line[4:] != "/dev/null":
                path = _unquote(line[4:]).removeprefix("b/")
                if path not in files:              # 'diff --git' 줄로 경로를 못 읽은 경우 (경로에 ' b/' 등)
                    files[path] = files.pop(next(k for k, v in files.items() if v is cur))
                cur = files[path]
        elif line.startswith("@@"):
            continue
        elif line.startswith("+"):
            cur["plus"].append(line[1:])
        elif line.startswith("-"):
            cur["minus"].append(line[1:])
    return files


def warnings(diff: str | None) -> list[str]:
    out: list[str] = []
    changed = 0
    for path, f in _files(diff or "").items():
        plus, minus = "\n".join(f["plus"]), "\n".join(f["minus"])
        if CONTROL.search(plus):
            out.append(f"추가한 줄에 제어 문자: {path}")
        if f["renamed_from"] and f["renamed_from"].startswith("tests/"):
            out.append(f"테스트 파일 이름 변경: {f['renamed_from']} → {path}")
        if path.startswith("tests/"):
            if f["deleted"]:
                out.append(f"테스트 파일 삭제: {path}")
            elif not (f["new"] and REPRO.match(path)):
                out.append(f"기존 테스트 변경: {path}")
            if TEST_SKIP.search(plus):
                out.append(f"테스트 건너뛰기(skip·xfail) 추가: {path}")
            continue
        changed += len(f["plus"]) + len(f["minus"])
        lost = sum(bool(CHECKS.match(x)) for x in f["minus"]) - sum(bool(CHECKS.match(x)) for x in f["plus"])
        if lost > 0:
            out.append(f"raise·assert {lost}개 줄어듦: {path}")
        before, after = GUARD_CALL.findall(minus), GUARD_CALL.findall(plus)
        removed = sorted({n for n in before if before.count(n) > after.count(n)})
        if removed:
            out.append(f"검사 호출 삭제 ({', '.join(removed)}): {path}")
        for _, rx, desc in DANGEROUS:
            if len(rx.findall(plus)) > len(rx.findall(minus)):
                out.append(f"{desc} 코드 추가: {path}")
    if changed > MAX_CHANGED_LINES:
        out.append(f"수정 규모가 큼 (서비스 코드 {changed}줄 변경)")
    return out

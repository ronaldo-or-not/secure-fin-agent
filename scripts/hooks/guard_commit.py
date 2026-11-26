#!/usr/bin/env python3
"""Claude Code PreToolUse 훅: 커밋 관문(git pre-commit 훅)을 우회하는 Bash 명령을 실행 전에 막는다.

막는 것
- git commit --no-verify / -n (pre-commit 훅 건너뛰기)
- core.hooksPath 변경 (git -c core.hooksPath=..., git config core.hooksPath ...) → 관문 자체를 바꾸기
- `make check | ...` 처럼 점검 출력을 파이프로 넘긴 명령에서의 커밋 (파이프의 종료 코드는 마지막 명령의 것)

입력: stdin JSON {"tool_name": "Bash", "tool_input": {"command": "..."}}
출력: 막을 때만 permissionDecision=deny JSON. 통과면 아무것도 출력하지 않는다.
"""
from __future__ import annotations

import json
import re
import shlex
import sys

_HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?[^\n]*\n.*?\n[ \t]*\1[ \t]*(?=\n|$)", re.DOTALL)
_SET_HOOKS_PATH = [
    re.compile(r"\bgit\b[^\n;&|]*\s-c\s*['\"]?core\.hooksPath"),                 # git -c core.hooksPath=... commit
    re.compile(r"\bgit\s+config\b(?![^\n;&|]*--(get|list)\b)[^\n;&|]*\bcore\.hooksPath"),  # git config core.hooksPath X (읽기는 허용)
]


def _strip_heredocs(command: str) -> str:
    """heredoc 본문(커밋 메시지, 파일 내용 등)은 실행되는 명령이 아니라 데이터라서 검사에서 뺀다.

    처음 버전은 명령 문자열 전체를 검사해서, 커밋 메시지에 'core.hooksPath'라는 단어가 있다는 이유로 정상 커밋을 막았고,
    그 오탐을 고치려는 수정 명령(코드에 같은 단어가 들어 있음)까지 막았다 (Day 6, 실제로 일어남).
    """
    return _HEREDOC.sub("<<HEREDOC", command)


def reasons(command: str) -> list[str]:
    found = []
    command = _strip_heredocs(command)
    if any(p.search(command) for p in _SET_HOOKS_PATH):
        found.append("core.hooksPath 변경은 커밋 관문을 바꾸는 것이라 막음")
    for seg in re.split(r"&&|\|\||;|\n", command):
        if not re.search(r"\bgit\b.*\bcommit\b", seg):
            continue
        try:
            tokens = shlex.split(seg)
        except ValueError:
            tokens = seg.split()
        after = tokens[tokens.index("commit") + 1:] if "commit" in tokens else []
        for t in after:
            if t == "--no-verify" or (t.startswith("-") and not t.startswith("--") and "n" in t[1:]
                                      and not t.startswith("-m")):
                found.append(f"git commit {t} 는 pre-commit 점검을 건너뛰므로 막음")
                break
    if re.search(r"\bgit\b[^\n]*\bcommit\b", command) and re.search(r"make\s+check[^|&;\n]*\|(?!\|)", command):
        found.append("make check 출력을 파이프로 넘기면 점검이 실패해도 다음 명령이 실행될 수 있어 막음 "
                     "(출력을 줄이려면 make check > 파일 2>&1)")
    return found


def main() -> int:
    data = json.load(sys.stdin)
    if data.get("tool_name") != "Bash":
        return 0
    found = reasons(data.get("tool_input", {}).get("command", ""))
    if found:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": "커밋 관문 우회 차단: " + "; ".join(found)}}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

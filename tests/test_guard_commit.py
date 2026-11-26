"""커밋 관문 우회 차단 훅(scripts/hooks/guard_commit.py) 테스트."""
import importlib.util
import json
import subprocess
import sys

import pytest

from secure_fin_agent.config import PROJECT_ROOT

GUARD = PROJECT_ROOT / "scripts" / "hooks" / "guard_commit.py"
spec = importlib.util.spec_from_file_location("guard_commit", GUARD)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


@pytest.mark.parametrize("cmd", [
    "git commit --no-verify -m x", "git commit -nm x", "git commit -n -m x",
    "git -c core.hooksPath=/dev/null commit -m x", "git config core.hooksPath /tmp",
    "make check | grep passed && git commit -m x",  # Day 5에 실제로 점검 실패 후 커밋된 형태
    "make check | tail -3; git commit -m x",
    "git config core.hooksPath /tmp && git commit -m x",
    # heredoc을 빼도 heredoc 밖의 우회는 여전히 막는다
    "git commit --no-verify -F - <<'EOF'\n메시지\nEOF",
])
def test_blocks_bypass(cmd):
    assert guard.reasons(cmd)


@pytest.mark.parametrize("cmd", [
    "ls", "git status", 'git commit -m "검사 -n 문구"', "git commit -am x",
    "make check > /tmp/l 2>&1 && git commit -m x", "make check || echo fail", "make hooks",
    "git log --oneline | head", 'git commit -F - <<EOF\n제목\nEOF',
    "git config --get core.hooksPath",  # 값을 읽기만 하는 것은 허용
    # 실제 오탐 (Day 6): 커밋 메시지·코드(heredoc)에 관문 관련 단어가 들어간 정상 명령
    "git commit -q -F - <<'EOF'\n관문: core.hooksPath 변경과 --no-verify, make check | 파이프를 막음\nEOF",
    "python3 - <<'EOF'\ns = 'git commit --no-verify; git config core.hooksPath x; make check | grep'\nEOF",
])
def test_allows_normal(cmd):
    assert not guard.reasons(cmd)


def test_hook_protocol_output():
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git commit --no-verify -m x"}})
    out = subprocess.run([sys.executable, str(GUARD)], input=payload, capture_output=True, text=True, check=True).stdout
    decision = json.loads(out)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny" and "pre-commit" in decision["permissionDecisionReason"]
    ok = json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}})
    assert subprocess.run([sys.executable, str(GUARD)], input=ok, capture_output=True, text=True,
                          check=True).stdout == ""


def test_settings_wire_the_guard():
    settings = json.loads((PROJECT_ROOT / ".claude" / "settings.json").read_text())
    cmds = [h["command"] for e in settings["hooks"]["PreToolUse"] if e["matcher"] == "Bash" for h in e["hooks"]]
    assert any("guard_commit.py" in c for c in cmds)


def test_pre_commit_runs_check_script():
    hook = (PROJECT_ROOT / ".githooks" / "pre-commit").read_text()
    assert "scripts/check.sh" in hook and "exec" in hook

"""스테이징: 배포 저장소 복제 + 승인 대상 diff. 검증자의 재현 확인과 배포 담당이 같이 쓴다 (Day 14 검토 후).

검토에서 재현된 것
- 검증자의 스테이징 재현이 LLM diff를 샌드박스 없이 호스트에서 실행했다 (diff가 fin_service/__init__.py에 os.system을 넣어도 실행됨)
  → 재현 요청을 pytest 파일로 만들어 bwrap 샌드박스(sandbox.run_tests: 네트워크·홈 차단, 환경 변수 미전달)에서 돌린다
- 배포 담당이 diff 경로·모드를 보지 않았다 (git apply는 심볼릭 링크 생성·모드 변경·tests/ 수정도 적용한다)
  → 기존 fin_service/*.py 수정과 새 tests/test_repro_*.py(100644)만 허용
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPRO_NEW = re.compile(r"^tests/test_repro_[a-z0-9_]{1,40}\.py$")
SERVICE_PY = re.compile(r"^fin_service/[A-Za-z0-9_]+\.py$")
REPLAY_TEST = "tests/test_zz_staging_replay.py"


def diff_policy(diff: str) -> str | None:
    """허용되지 않는 변경이면 이유. 기존 fin_service/*.py 수정, 새 tests/test_repro_*.py(일반 파일)만 허용."""
    blocks = re.split(r"^(?=diff --git )", diff, flags=re.MULTILINE)
    seen = 0
    for block in blocks:
        if not block.startswith("diff --git "):
            if block.strip():
                return "diff 머리 앞에 다른 내용"
            continue
        seen += 1
        header = block.split("\n@@", 1)[0]
        m = re.match(r"diff --git a/(\S+) b/(\S+)\n", header)
        if not m or m.group(1) != m.group(2):
            return f"경로를 읽을 수 없거나 이름 변경: {header.splitlines()[0][:120]}"
        path = m.group(2)
        for bad in ("rename ", "copy ", "old mode", "new mode", "deleted file mode", "similarity", "Binary files", "GIT binary"):
            if f"\n{bad}" in header:
                return f"{path}: 허용되지 않는 변경 ({bad.strip()})"
        new = re.search(r"\nnew file mode (\d+)", header)
        if new:
            if not REPRO_NEW.match(path) or new.group(1) != "100644":
                return f"{path}: 새 파일은 tests/test_repro_*.py(일반 파일)만"
        elif not SERVICE_PY.match(path):
            return f"{path}: 기존 파일 수정은 fin_service/*.py만"
    return None if seen else "diff 없음"


def git(root: Path, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(["git", *args], cwd=root, input=stdin, capture_output=True, text=True, check=True).stdout


def apply_index(root: Path, diff: str) -> str:
    """diff를 작업 트리와 인덱스에 적용하고 인덱스 트리 해시를 돌려준다 (적용 결과 비교용)."""
    git(root, "apply", "--index", "--whitespace=nowarn", "-", stdin=diff)
    return git(root, "write-tree").strip()


def stage(deployed: Path, diff: str, target: Path) -> str:
    subprocess.run(["git", "clone", "-q", str(deployed), str(target)], check=True, capture_output=True)
    return apply_index(target, diff)


def replay_test(trigger: dict) -> str:
    return (
        "from fastapi.testclient import TestClient\n\nfrom fin_service.main import create_app\n\n\n"
        "def test_staging_replay():\n"
        "    client = TestClient(create_app(alert_sender=lambda payload: None), raise_server_exceptions=False)\n"
        f"    r = client.request({trigger['method']!r}, {trigger['path']!r}, json={trigger['json']!r})\n"
        "    assert r.status_code == 200, r.status_code\n")


def replay_in_sandbox(ws: Path, trigger: dict, backend: str = "bwrap") -> dict:
    """장애 요청을 스테이징 코드에 다시 보낸다. 샌드박스에서 pytest로 (호스트에서 diff 코드를 직접 실행하지 않음)."""
    from secure_fin_agent.mcp_server import sandbox
    (ws / REPLAY_TEST).write_text(replay_test(trigger), encoding="utf-8")
    try:
        return sandbox.run_tests(ws, [REPLAY_TEST], backend=backend)
    finally:
        (ws / REPLAY_TEST).unlink(missing_ok=True)

"""작업 공간 테스트를 외부 통신 없이 실행한다.

백엔드 (설정으로 명시적으로 고른다. 조용히 다른 방식으로 바꾸지 않는다)
- bwrap: Linux bubblewrap. GPU 서버에서 쓴다. 네트워크 네임스페이스 분리(--unshare-net)로 외부·localhost 모두 차단.
  홈 폴더를 빈 tmpfs로 가리고 파이썬·가상환경·작업 공간만 읽기 전용으로 다시 붙인다.
  (Agent가 고친 코드가 테스트로 실행되므로, 키·SSH 파일을 읽어 출력으로 흘리지 못하게)
- none: 격리 없음. 개발 PC 테스트 전용이며 결과에 unsandboxed=true로 표시한다.
Docker(--network none)는 Mac에서 쓸 수 있지만 서비스 의존성이 든 이미지가 아직 없다 (미구현).

검증 (Day 6, GPU 서버): 샌드박스 밖에서는 huggingface.co:443 연결 성공, bwrap 안에서는 DNS 실패,
같은 서버의 Ollama(127.0.0.1:11500)도 연결 거부. tests/test_mcp_tools.py 가 Linux에서 다시 확인한다.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# tests/파일.py 또는 tests/파일.py::테스트[파라미터]. 옵션(-p, --rootdir 등)이나 경로 탈출은 들어올 수 없다
SELECTOR_RE = re.compile(r"^tests/[A-Za-z0-9_/]+\.py(::[A-Za-z0-9_]+(\[[A-Za-z0-9_.,\-]*\])?)?$")
_RESULT_LINE = re.compile(r"^(FAILED|ERROR) (\S+)")
MAX_OUTPUT = 4000


class SandboxError(Exception):
    pass


def _symlinks_on_chain(path: Path) -> list[tuple[str, str]]:
    """path를 따라가며 만나는 심볼릭 링크 (링크 경로, 링크 내용)를 모두 모은다.

    uv 가상환경의 python은 `.venv/bin/python → …/cpython-3.12-…/bin/python3.12` 이고, 중간의 `cpython-3.12-…`도
    `cpython-3.12.14-…`를 가리키는 링크다. 최종 폴더만 붙이면 중간 링크가 없어서 샌드박스 안에서 python을 못 찾는다
    (GPU 서버에서 실제로 실패해서 발견).
    """
    links, seen, todo = [], set(), [Path(path)]
    while todo:
        p = todo.pop()
        parts = p.parts
        for i in range(1, len(parts) + 1):
            comp = Path(*parts[:i])
            if comp.is_symlink() and str(comp) not in seen:
                seen.add(str(comp))
                target = os.readlink(comp)
                links.append((str(comp), target))
                todo.append((comp.parent / target) / Path(*parts[i:]) if i < len(parts) else comp.parent / target)
                break
    return links


def _bwrap_prefix(workspace: Path) -> list[str]:
    if shutil.which("bwrap") is None:
        raise SandboxError("bwrap 없음 (Linux에서만 지원)")
    home = Path.home()
    keep = {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), Path(sys.executable).resolve().parent.parent,
            workspace.resolve()}
    # /run을 가린다: docker 소켓(/run/docker.sock, /var/run은 /run 링크)이 보이면, docker 그룹 계정에서는 샌드박스 안 코드가
    # 호스트 root 권한을 얻는다. 네트워크 분리(--unshare-net)는 파일로 된 유닉스 소켓을 막지 못한다 (Day 18 서버에서 재현: 접속 성공).
    # /home도 가린다 (다른 사용자 홈 목록). 자기 홈은 그 위에 다시 tmpfs로 만들고 필요한 경로만 되붙인다
    cmd = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run",
           "--unshare-net", "--unshare-pid", "--die-with-parent"]
    if home.is_relative_to("/home"):
        cmd += ["--tmpfs", "/home"]
    cmd += ["--tmpfs", str(home)]
    for path in sorted(keep):
        cmd += ["--ro-bind", str(path), str(path)]
    for link, target in _symlinks_on_chain(Path(sys.executable)):
        if Path(link).is_relative_to(home) and not any(Path(link).is_relative_to(k) for k in keep):
            cmd += ["--symlink", target, link]  # 홈을 가린 tmpfs 위에 링크를 다시 만든다
    return cmd


def _junit_counts(path: Path) -> dict | None:
    """pytest --junitxml 결과의 개수 (testsuite 속성 합). 파일이 없거나 깨졌으면 None (예: 테스트 전에 프로세스가 끝남)."""
    import xml.etree.ElementTree as ET

    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    counts = {k: sum(int(s.get(k, 0)) for s in suites) for k in ("tests", "failures", "errors", "skipped")}
    counts["passed"] = counts["tests"] - counts["failures"] - counts["errors"] - counts["skipped"]
    return counts


def run_tests(workspace: Path, selectors: list[str] | None = None, backend: str = "bwrap",
              timeout: int = 300, junit: bool | Path = False) -> dict:
    """junit=True면 pytest --junitxml로 테스트 개수를 따로 센다 (채점 v2: 요약 줄 글자 대신 구조화된 개수).
    결과 파일은 작업 공간 밖의 새 임시 폴더에 쓰고, bwrap에서는 그 폴더만 쓰기 가능으로 붙인다.
    한계: 테스트되는 코드도 같은 프로세스라 그 파일을 쓸 수 있다 (실수로 생기는 오판을 막는 장치이지 위조 방지가 아니다)."""
    broker = os.environ.get("SFA_SANDBOX_BROKER")
    if broker and backend == "bwrap" and junit in (True, False):
        # Day 19: 실행기가 bwrap 안에 있으면 bwrap을 다시 만들 수 없다 → 바깥의 테스트 실행 대리에 맡긴다 (sandbox_broker.py)
        from secure_fin_agent.mcp_server.sandbox_broker import client_run
        return client_run(broker, Path(workspace), selectors, timeout, bool(junit))
    if junit is True:
        import tempfile

        with tempfile.TemporaryDirectory(prefix="sfa-junit-") as d:
            out = run_tests(workspace, selectors, backend, timeout, junit=Path(d))
        return out
    workspace = Path(workspace).resolve()
    selectors = selectors or ["tests"]
    for s in selectors:
        if s != "tests" and (not SELECTOR_RE.fullmatch(s) or ".." in s):
            raise SandboxError(f"허용되지 않는 테스트 선택자: {s!r} (예: tests/test_tax.py::test_vat)")
    if backend == "bwrap":
        prefix = _bwrap_prefix(workspace)
    elif backend == "none":
        prefix = []
    else:
        raise SandboxError(f"지원하지 않는 샌드박스: {backend!r}")
    extra = []
    if isinstance(junit, Path):
        if backend == "bwrap":
            prefix = [*prefix, "--bind", str(junit), str(junit)]
        extra = [f"--junitxml={junit / 'junit.xml'}"]
    cmd = [*prefix, sys.executable, "-m", "pytest", *selectors, "-q", "--tb=short", "-rfE", "-p", "no:cacheprovider",
           *extra]
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(workspace), "PYTHONDONTWRITEBYTECODE": "1",
           "HOME": str(Path.home()), "LANG": "C.UTF-8",
           "COLUMNS": "400"}  # 요약 줄의 실패 이유가 화면 폭에 맞춰 잘리지 않게 (Day 10: "AssertionEr..."로 잘려 재현 판정 오류)  # 부모 프로세스의 환경변수(키 등)를 넘기지 않는다
    try:
        proc = subprocess.run(cmd, cwd=workspace, env=env, capture_output=True, text=True, timeout=timeout,
                              check=False)
    except subprocess.TimeoutExpired:
        timed_out = {"status": "timeout", "timeout_s": timeout, "sandbox": backend, "unsandboxed": backend == "none"}
        return {**timed_out, "junit": None} if extra else timed_out
    out = proc.stdout + proc.stderr
    failed = sorted({m.group(2) for line in proc.stdout.splitlines() if (m := _RESULT_LINE.match(line))})
    summary = next((ln for ln in reversed(proc.stdout.splitlines()) if re.search(r"\d+ (passed|failed|error)", ln)), "")
    status = {0: "passed", 1: "failed"}.get(proc.returncode, "error")
    result = {"status": status, "exit_code": proc.returncode, "summary": summary.strip("= "), "failed": failed,
              "output_tail": out[-MAX_OUTPUT:], "sandbox": backend, "unsandboxed": backend == "none"}
    if extra:
        result["junit"] = _junit_counts(junit / "junit.xml")
    return result


def default_backend() -> str:
    """환경변수 SFA_SANDBOX로 정한다. 없으면 bwrap (없으면 run_tests가 실패한다. 조용히 격리를 끄지 않음)."""
    return os.environ.get("SFA_SANDBOX", "bwrap")

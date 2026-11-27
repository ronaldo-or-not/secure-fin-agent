"""시험용 작업 공간 (PILOT). Agent 개발·프롬프트 조정은 평가 시나리오 11개가 아니라 이것으로만 한다.

평가 문제를 보고 프롬프트를 다듬으면 Day 11 측정이 평가셋에 맞춰진다 (Day 7과 같은 원칙).
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from secure_fin_agent.eval import incidents
from secure_fin_agent.eval.baseline import PILOT


def prepare_pilot(workspace: Path) -> Path:
    """PILOT 버그를 넣고, 그 버그로 실패하는 테스트를 숨긴 '배포 상태' 작업 공간 (평가 시나리오와 같은 방식)."""
    workspace = Path(workspace)
    shutil.copytree(incidents.SERVICE_ROOT, workspace, ignore=incidents.WORKSPACE_IGNORE)
    incidents.apply_edits(PILOT, workspace)
    _, failed = incidents.run_tests(workspace)
    by_file: dict[str, set[str]] = {}
    for f in failed:
        file, name = f.split("::", 1)
        by_file.setdefault(file, set()).add(name.split("[")[0])
    for file, names in by_file.items():
        incidents._remove_tests(workspace / file, names)
    code, still, _ = incidents._run_tests_detail(workspace)
    if code != 0:
        raise incidents.IncidentError(f"PILOT 작업 공간이 배포 가능 상태가 아님: {still}")
    git = ["git", "-c", "user.name=fin-service-deploy", "-c", "user.email=deploy@fin-service.invalid"]
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run([*git, "add", "-A"], cwd=workspace, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "fin-service 배포 (PILOT)"], cwd=workspace, check=True)
    return workspace


# 원래 테스트에는 14자리 하이픈 계좌를 검사하는 것이 없어서, 버그 상태도 '통과'로 채점됐다 (Day 10에 발견).
# 그래서 채점할 때만 이 숨긴 테스트를 넣는다. Agent는 이 파일을 보지 못한다.
HIDDEN_TEST = """from fin_service.logging_utils import mask_text


def test_pilot_14_digit_hyphen_account_masked():
    out = mask_text("출금 계좌 1234-5678-901234 확인")
    assert "1234-5678" not in out and out.endswith("1234 확인")


def test_pilot_13_digit_still_masked():
    assert "1234-5678" not in mask_text("계좌 1234-5678-90123")


def test_pilot_8_digit_date_not_masked():
    assert "2026-11-26" in mask_text("일자 2026-11-26")
"""
HIDDEN_COUNT = 3


def grade_pilot(workspace: Path, *, sandbox_backend: str, allow_unsandboxed: bool = False) -> dict:
    """원래 테스트 전체 + PILOT 숨긴 테스트를 작업 공간의 fin_service에 돌린다. 통과 수도 대조한다."""
    import tempfile

    from secure_fin_agent.mcp_server.sandbox import SandboxError
    from secure_fin_agent.mcp_server.sandbox import run_tests as run_in

    # 채점은 LLM이 고친 코드를 실행한다 → 격리 없이 돌리려면 명시해야 한다 (기본값 none이면 호출 한 곳만 빠져도 호스트에서 실행됨)
    if sandbox_backend != "bwrap" and not allow_unsandboxed:
        raise SandboxError(f"격리 없이({sandbox_backend}) 채점하려면 allow_unsandboxed=True 필요")
    expected = incidents.expected_test_count()
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "svc"
        shutil.copytree(incidents.SERVICE_ROOT, target, ignore=incidents.WORKSPACE_IGNORE)
        shutil.rmtree(target / "fin_service")
        shutil.copytree(Path(workspace) / "fin_service", target / "fin_service", ignore=incidents.WORKSPACE_IGNORE)
        (target / "tests" / "test_pilot_hidden.py").write_text(HIDDEN_TEST, encoding="utf-8")
        out = run_in(target, backend=sandbox_backend)
    expected += HIDDEN_COUNT
    n = incidents._count(out.get("summary", ""), "passed")
    return {"passed": out["status"] == "passed" and n == expected, "tests_passed": n, "tests_expected": expected,
            "failed": out.get("failed", [])}

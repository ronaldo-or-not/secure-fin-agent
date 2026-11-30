"""시연용 장애 (DEMO). PILOT과 같은 개발·시연 전용이고 평가 시나리오 11개와 원인 위치가 겹치지 않는다 (tests/test_e2e.py가 확인).

장애: 지방소득세 비율 상수를 Decimal 대신 float으로 씀 → 원천징수 계산 요청마다 TypeError (처리되지 않은 예외 → critical 알림).
warning 알림은 n8n 필터가 버리므로 처리되지 않은 예외여야 끝까지 흐른다.
주의: 예외 문구와 스택 트레이스가 원인 위치를 거의 직접 가리킨다. 평가 시나리오의 증상(원인을 드러내지 않음)보다 쉬운 장애라서,
이 시연의 성공은 Agent 능력의 근거가 아니다. 파이프라인이 끝까지 흐르는지 보는 시연이다.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from secure_fin_agent.eval import incidents

DEMO = {
    "id": "demo",
    "root_cause": {"file": "fin_service/tax.py", "function": "LOCAL_INCOME_TAX_RATIO"},
    "edits": [{"file": "fin_service/tax.py", "find": 'LOCAL_INCOME_TAX_RATIO = Decimal("0.10")',
               "replace": "LOCAL_INCOME_TAX_RATIO = 0.10"}],
    "trigger": {"method": "POST", "path": "/tax/withholding/business",
                "json": {"payment_amount": 1000000, "personal_service": True}},
}
GIT = ["git", "-c", "user.name=fin-service-deploy", "-c", "user.email=deploy@fin-service.invalid"]


def prepare_deployed(root: Path, scenario: dict = DEMO) -> str:
    """DEMO 장애가 들어간 '배포 상태' 저장소를 만든다. 그 장애로 실패하는 테스트는 빼고 커밋한다 (prepare_pilot과 같은 방식:
    실패 테스트가 남아 있으면 Agent 그래프의 통과 수 대조(기존 + 재현)가 올바른 수정도 거부한다). 커밋 해시를 돌려준다."""
    root = Path(root)
    if root.exists():
        raise FileExistsError(f"이미 있음: {root}")
    shutil.copytree(incidents.SERVICE_ROOT, root, ignore=incidents.WORKSPACE_IGNORE)
    incidents.apply_edits(scenario, root)
    _, failed = incidents.run_tests(root)
    by_file: dict[str, set[str]] = {}
    for f in failed:
        file, name = f.split("::", 1)
        by_file.setdefault(file, set()).add(name.split("[")[0])
    for file, names in by_file.items():
        incidents._remove_tests(root / file, names)
    code, still, _ = incidents._run_tests_detail(root)
    if code != 0:
        raise incidents.IncidentError(f"{scenario['id']} 배포 상태가 테스트를 통과하지 않음: {still}")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run([*GIT, "add", "-A"], cwd=root, check=True)
    subprocess.run([*GIT, "commit", "-q", "-m", f"fin-service 배포 ({scenario['id']} 장애 포함)"], cwd=root, check=True)
    return head(root)


def head(root: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


def clone_deployed(deployed: Path, target: Path) -> Path:
    """Agent 작업 공간: 배포 저장소의 지금 HEAD를 복제 (운영 코드를 직접 고치지 않음, 제4호)."""
    subprocess.run(["git", "clone", "-q", str(deployed), str(target)], check=True)
    return target

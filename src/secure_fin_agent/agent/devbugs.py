"""개발용 버그 (Day 16). Agent 개선은 PILOT·DEMO와 이 버그로만 시험한다. 평가 시나리오 11개와 붙들 장애 세트(heldout)는 측정 전용.

PILOT과 같은 방식: 버그를 넣고 그 버그로 깨지는 원래 테스트를 뺀 '배포 상태' 작업 공간 → Agent → 원래 테스트 전체 + 숨긴 테스트로 채점.
증상은 평가 시나리오처럼 원인(파일·함수)을 드러내지 않게 쓴다. 원인 위치는 11개·PILOT·DEMO·heldout과 겹치지 않는다 (tests/test_devbugs.py).
결과는 탐색 실행(data/eval/agent/exploratory/)이고 문서 숫자로 쓰지 않는다.
"""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from secure_fin_agent.eval import incidents

DEV = [
    {"id": "dev1",
     "symptom": "[세무 점검] 계속·반복 공급이 아닌 사업소득 지급 건 중 원천징수 소득세가 정확히 1,000원인 건이 징수되지 않고 0원으로 처리됨. "
                "1,000원 미만만 징수하지 않아야 함.",
     "root_cause": {"file": "fin_service/tax.py", "function": "business_income_withholding"},
     "edits": [{"file": "fin_service/tax.py", "find": "if not personal_service and income_tax < SMALL_AMOUNT_EXEMPTION:",
                "replace": "if not personal_service and income_tax <= SMALL_AMOUNT_EXEMPTION:"}],
     "hidden_test": "from fin_service.tax import business_income_withholding\n\n\n"
                    "def test_dev1_exactly_1000_won_is_collected():\n"
                    "    r = business_income_withholding(33_340, personal_service=False)  # 3% = 1000.2 → 10원 절사 1000\n"
                    "    assert r.income_tax == 1000\n"},
    {"id": "dev2",
     "symptom": "[고객 민원] 이체 내역 알림에 마스킹된 계좌번호의 보이는 끝자리가 3자리뿐이라 고객이 어느 계좌인지 구분하지 못함. 정책은 끝 4자리 표시.",
     "root_cause": {"file": "fin_service/logging_utils.py", "function": "mask_account"},
     "edits": [{"file": "fin_service/logging_utils.py", "find": "    keep_from = digits - 4\n",
                "replace": "    keep_from = digits - 3\n"}],
     "hidden_test": "from fin_service.logging_utils import mask_account\n\n\n"
                    "def test_dev2_keeps_last_four_digits():\n"
                    "    assert mask_account('110-123-456789') == '***-***-**6789'\n"},
    {"id": "dev3",
     "symptom": "[개인정보 점검] 외국인 고객의 외국인등록번호가 알림 로그에 가려지지 않은 채 남아 있음. 내국인 주민등록번호는 정상적으로 가려짐.",
     "root_cause": {"file": "fin_service/logging_utils.py", "function": "RRN_RE"},
     "edits": [{"file": "fin_service/logging_utils.py", "find": 'RRN_RE = re.compile(r"(?<!\\d)\\d{6}-?[1-8]\\d{6}(?!\\d)")',
                "replace": 'RRN_RE = re.compile(r"(?<!\\d)\\d{6}-?[1-4]\\d{6}(?!\\d)")'}],
     "hidden_test": "from fin_service.logging_utils import mask_text\n\n\n"
                    "def test_dev3_foreigner_registration_number_masked():\n"
                    "    out = mask_text('외국인등록번호 900101-5234567 확인')\n"
                    "    assert '5234567' not in out and '900101' not in out\n"},
]
BY_ID = {d["id"]: d for d in DEV}


def prepare_dev(dev_id: str, workspace: Path) -> Path:
    from secure_fin_agent.e2e.scenario import prepare_deployed
    prepare_deployed(Path(workspace), BY_ID[dev_id])
    return Path(workspace)


def grade_dev(dev_id: str, workspace: Path, *, sandbox_backend: str, allow_unsandboxed: bool = False) -> dict:
    """원래 테스트 전체 + 숨긴 테스트를 작업 공간의 fin_service에 돌린다. 통과 수도 대조한다 (grade_pilot과 같은 방식)."""
    from secure_fin_agent.mcp_server.sandbox import SandboxError
    from secure_fin_agent.mcp_server.sandbox import run_tests as run_in

    if sandbox_backend != "bwrap" and not allow_unsandboxed:
        raise SandboxError(f"격리 없이({sandbox_backend}) 채점하려면 allow_unsandboxed=True 필요")
    expected = incidents.expected_test_count() + 1
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "svc"
        shutil.copytree(incidents.SERVICE_ROOT, target, ignore=incidents.WORKSPACE_IGNORE)
        shutil.rmtree(target / "fin_service")
        shutil.copytree(Path(workspace) / "fin_service", target / "fin_service", ignore=incidents.WORKSPACE_IGNORE)
        (target / "tests" / f"test_{dev_id}_hidden.py").write_text(BY_ID[dev_id]["hidden_test"], encoding="utf-8")
        out = run_in(target, backend=sandbox_backend)
    n = incidents._count(out.get("summary", ""), "passed")
    return {"passed": out["status"] == "passed" and n == expected, "tests_passed": n, "tests_expected": expected,
            "failed": out.get("failed", [])}

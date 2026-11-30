"""Day 15: 알림의 예외 종류로 서비스 코드 안에서 실패하는 재현 테스트도 유효 (Day 14 끝까지 시연에서 찾은 공백).

작업 공간은 DEMO 배포 저장소 (평가 시나리오 11개는 쓰지 않는다). LLM은 가짜, 툴은 진짜.
"""
import pytest

from secure_fin_agent.agent.graph import raised_in_service, run_agent
from secure_fin_agent.agent.llm import ScriptedLLM
from secure_fin_agent.agent.tools import AgentTools
from secure_fin_agent.e2e.scenario import clone_deployed, prepare_deployed

SYMPTOM = "원천징수 계산 요청이 500. TypeError: unsupported operand type(s) for *: 'decimal.Decimal' and 'float'"
CAUSE = {"file": "fin_service/tax.py", "function": "LOCAL_INCOME_TAX_RATIO"}
ANALYSIS = {"explanation": "float 상수", "root_cause": CAUSE, "files_to_read": ["fin_service/tax.py"]}
CALLS_BUGGY_CODE = {"explanation": "그대로 부르면 TypeError", "test_code":
                    "from fin_service.tax import business_income_withholding\n\n"
                    "def test_local_tax():\n    assert business_income_withholding(1000000).local_income_tax == 3000\n"}
OWN_MISTAKE = {"explanation": "인자 실수", "test_code":
               "from fin_service.tax import business_income_withholding\n\n"
               "def test_local_tax():\n    assert business_income_withholding(1000000, wrong=1).local_income_tax == 3000\n"}
FIX = {"explanation": "Decimal로", "root_cause": CAUSE, "edits": [
    {"file": "fin_service/tax.py", "find": "LOCAL_INCOME_TAX_RATIO = 0.10", "replace": 'LOCAL_INCOME_TAX_RATIO = Decimal("0.10")'}]}


@pytest.fixture(scope="module")
def deployed(tmp_path_factory):
    root = tmp_path_factory.mktemp("demo") / "deployed"
    prepare_deployed(root)
    return root


def run(deployed, tmp_path, repro, expected_error):
    ws = clone_deployed(deployed, tmp_path / "ws")
    llm = ScriptedLLM({"analyze": [ANALYSIS], "repro": [repro], "propose": [FIX]})
    return run_agent(SYMPTOM, llm, AgentTools(ws, sandbox_backend="none", allow_unsandboxed=True),
                     expected_error=expected_error), llm


def test_exception_from_service_code_is_a_valid_repro_when_the_alert_names_it(deployed, tmp_path):
    out, llm = run(deployed, tmp_path, CALLS_BUGGY_CODE, "TypeError")
    assert out["status"] == "fixed_candidate" and out["repro_valid"] and out["repro_attempts"] == 1
    repro_prompt = next(m for node, m in llm.calls if node == "repro")[1]["content"]
    assert "알림의 예외는 TypeError" in repro_prompt


def test_without_the_alert_exception_behaviour_is_unchanged(deployed, tmp_path):
    # 평가 시나리오처럼 예외 종류가 없으면 예전 규칙 그대로: 예외로 실패한 재현은 무효 → 근거 약함
    out, llm = run(deployed, tmp_path, CALLS_BUGGY_CODE, None)
    assert out["status"] == "unverified_candidate" and not out["repro_valid"] and out["repro_attempts"] == 2
    assert "알림의 예외" not in next(m for node, m in llm.calls if node == "repro")[1]["content"]


@pytest.mark.parametrize(("repro", "expected"), [(OWN_MISTAKE, "TypeError"), (CALLS_BUGGY_CODE, "ValueError"),
                                                 (CALLS_BUGGY_CODE, "Type.*")],
                         ids=["own_mistake_same_type", "different_type", "not_a_name"])
def test_other_exceptions_stay_invalid(deployed, tmp_path, repro, expected):
    out, _ = run(deployed, tmp_path, repro, expected)
    assert not out["repro_valid"] and out["status"] != "fixed_candidate"


SHORT_TB = """=================================== FAILURES ===================================
_________________________________ test_real __________________________________
tests/test_repro_incident.py:4: in test_real
    assert f(1).x == 3
fin_service/tax.py:70: in f
    y = a * b
E   TypeError: unsupported operand
_____________________________ test_own_mistake _______________________________
tests/test_repro_incident.py:7: in test_own_mistake
    assert f(1, wrong=1).x == 3
E   TypeError: f() got an unexpected keyword argument 'wrong'
=========================== short test summary info ============================
"""


def test_raised_in_service_reads_the_last_frame():
    assert raised_in_service(SHORT_TB, "tests/test_repro_incident.py::test_real")
    assert not raised_in_service(SHORT_TB, "tests/test_repro_incident.py::test_own_mistake")
    assert not raised_in_service(SHORT_TB, "tests/test_repro_incident.py::test_missing")       # 잘려서 구간 없음 → 무효
    assert not raised_in_service(SHORT_TB.split("fin_service/")[0], "tests/test_repro_incident.py::test_real")

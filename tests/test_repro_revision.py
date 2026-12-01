"""Day 16: 같은 수정안 반복 + 재현 테스트만 실패 → 재현 테스트를 한 번 다시 쓴다 (개발용 버그 3/4에서 관찰한 실패).

작업 공간은 개발용 버그 dev2 (평가 11개 아님). LLM은 가짜, 툴은 진짜.
"""
import pytest

from secure_fin_agent.agent.devbugs import grade_dev, prepare_dev
from secure_fin_agent.agent.graph import REPRO_PATH, run_agent
from secure_fin_agent.agent.llm import ScriptedLLM
from secure_fin_agent.agent.tools import AgentTools

SYMPTOM = "[고객 민원] 마스킹된 계좌번호의 보이는 끝자리가 3자리뿐. 정책은 끝 4자리 표시."
CAUSE = {"file": "fin_service/logging_utils.py", "function": "mask_account"}
ANALYSIS = {"explanation": "남길 자리 수", "root_cause": CAUSE, "files_to_read": ["fin_service/logging_utils.py"]}
IMPORT = "from fin_service.logging_utils import mask_account\n\n"
# 틀린 기대값을 덧붙인 재현: 장애 코드에서 실패(assert)하지만 올바른 수정 뒤에도 실패한다 (서버 관찰과 같은 모양)
OVERSPECIFIED = {"explanation": "과한 단정", "test_code": IMPORT +
                 "def test_mask():\n    assert mask_account('110-123-456789') == '***-***-**6789'\n"
                 "    assert mask_account('1234567890') == '1234567890'\n"}
GOOD = {"explanation": "끝 4자리", "test_code": IMPORT +
        "def test_mask():\n    assert mask_account('110-123-456789') == '***-***-**6789'\n"}
WEAKENED = {"explanation": "무른 테스트", "test_code": IMPORT +
            "def test_mask():\n    assert mask_account('110-123-456789').endswith('789')\n"}
FIX = {"explanation": "4자리", "root_cause": CAUSE,
       "edits": [{"file": "fin_service/logging_utils.py", "find": "keep_from = digits - 3", "replace": "keep_from = digits - 4"}]}


@pytest.fixture
def ws(tmp_path):
    return prepare_dev("dev2", tmp_path / "ws")


def run(ws, script):
    llm = ScriptedLLM(script)
    return run_agent(SYMPTOM, llm, AgentTools(ws, sandbox_backend="none", allow_unsandboxed=True), repro_revision=True), llm


def test_overspecified_repro_is_rewritten_once_and_the_fix_goes_through(ws):
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [OVERSPECIFIED], "propose": [FIX, FIX], "revise_repro": [GOOD]})
    # 후보까지 가지만 근거는 약함: 수정 실패를 본 뒤 다시 쓴 테스트라 무르게 바뀌었을 수 있다
    assert out["status"] == "unverified_candidate" and out["repro_valid"] and out["repro_revised"]
    nodes = [s["node"] for s in out["steps"]]
    assert nodes == ["gather", "analyze", "read", "repro", "propose", "apply", "test", "propose", "apply", "revise_repro", "test"]
    assert "1234567890" not in out["diff"]                                    # 최종 재현 테스트는 다시 쓴 것
    assert grade_dev("dev2", ws, sandbox_backend="none", allow_unsandboxed=True)["passed"]
    prompt = next(m for node, m in llm.calls if node == "revise_repro")[1]["content"]
    assert "재현 테스트만 실패" in prompt and "여전히 실패해야" in prompt


def test_a_weakened_repro_that_passes_on_buggy_code_is_refused(ws):
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [OVERSPECIFIED], "propose": [FIX, FIX], "revise_repro": [WEAKENED]})
    assert out["status"] == "failed" and "재현하지 못함" in out["stop_reason"]
    assert "1234567890" in (ws / REPRO_PATH).read_text(encoding="utf-8")     # 옛 재현 테스트를 돌려놓음


def test_revision_happens_at_most_once(ws):
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [OVERSPECIFIED], "propose": [FIX, FIX, FIX],
                      "revise_repro": [OVERSPECIFIED]})
    assert out["status"] == "failed"
    assert [s["node"] for s in out["steps"]].count("revise_repro") == 1


def test_repeated_fix_with_other_tests_failing_still_stops(ws):
    breaks_others = {**FIX, "edits": [{"file": "fin_service/logging_utils.py", "find": "keep_from = digits - 3",
                                       "replace": "keep_from = digits - 40"}]}
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD], "propose": [breaks_others, breaks_others],
                        "revise_repro": [GOOD]})
    assert out["status"] == "failed" and out["stop_reason"] == "직전과 같은 수정안 (반복)"
    assert not any(node == "revise_repro" for node, _ in llm.calls)


def test_revision_is_off_by_default_and_then_behaves_as_before_day16(ws):
    # 기본 꺼짐 (유지 규칙 미충족). 끄면 Day 16 전처럼 반복에서 바로 멈춘다
    llm = ScriptedLLM({"analyze": [ANALYSIS], "repro": [OVERSPECIFIED], "propose": [FIX, FIX], "revise_repro": [GOOD]})
    out = run_agent(SYMPTOM, llm, AgentTools(ws, sandbox_backend="none", allow_unsandboxed=True))
    assert out["status"] == "failed" and out["stop_reason"] == "직전과 같은 수정안 (반복)"
    assert not any(node == "revise_repro" for node, _ in llm.calls) and not out["repro_revised"]

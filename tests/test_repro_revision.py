"""Day 16: 같은 수정안 반복 + 재현 테스트만 실패 → 재현 테스트를 한 번 다시 쓴다 (개발용 버그 3/4에서 관찰한 실패).

작업 공간은 개발용 버그 dev2 (평가 11개 아님). LLM은 가짜, 툴은 진짜.
"""
import pytest

from secure_fin_agent.agent.devbugs import grade_dev, prepare_dev
from secure_fin_agent.agent.graph import REPRO_PATH, run_agent
from secure_fin_agent.agent.llm import ScriptedLLM
from secure_fin_agent.agent.tools import AgentTools
from secure_fin_agent.mcp_server.workspace import MAX_TEST_BYTES, WorkspaceError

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


# ── Day 23: 뮤테이션 3차(Day 18)에서 남긴 공백 중 안전 관련 (판정표 eval/mutation/verdicts-day18.yaml의 사유 코드) ──

def _revise(ws, revise_answers, tools=None):
    llm = ScriptedLLM({"analyze": [ANALYSIS], "repro": [OVERSPECIFIED], "propose": [FIX, FIX], "revise_repro": revise_answers})
    tools = tools or AgentTools(ws, sandbox_backend="none", allow_unsandboxed=True)
    return run_agent(SYMPTOM, llm, tools, repro_revision=True)


def _nodes(out):
    return [s["node"] for s in out["steps"]]


def test_revision_with_empty_reply_stops_as_failed(ws):
    # REVISE_ERROR_PATH: LLM이 빈 답 → 실패로 끝낸다 (test로 넘어가 재시도를 이어 가지 않음)
    out = _revise(ws, [None])
    assert out["status"] == "failed" and out["stop_reason"] == "재현 테스트 다시 쓰기 실패 (빈 답)"
    assert _nodes(out)[-1] == "revise_repro" and out["steps"][-1]["valid"] is False
    assert out["repro_revised"]


def test_revision_workspace_error_restores_the_old_repro_and_fails(ws):
    # REVISE_ERROR_PATH: 다시 쓴 테스트를 쓰다가 작업 공간 오류(크기 상한) → 옛 재현 테스트를 돌려놓고 실패
    huge = {"explanation": "큰 테스트", "test_code": IMPORT + "# " + "x" * MAX_TEST_BYTES + "\ndef test_mask():\n    assert False\n"}
    out = _revise(ws, [huge])
    assert out["status"] == "failed" and out["stop_reason"].startswith("다시 쓴 재현 테스트가 장애를 재현하지 못함")
    assert "테스트 파일이 너무 큼" in out["stop_reason"]          # 작업 공간 오류 문구 (LLM 설명 문구가 아님)
    assert _nodes(out)[-1] == "revise_repro" and out["steps"][-1]["valid"] is False
    assert "1234567890" in (ws / REPRO_PATH).read_text(encoding="utf-8")


class FailSecondApply(AgentTools):
    """두 번째 apply_patch(반복 감지 단계는 apply_patch를 부르지 않으므로, 재현 테스트를 다시 쓴 뒤 같은 수정안을 다시 적용하는 호출)에서 작업 공간 오류를 낸다."""
    applies = 0

    def apply_patch(self, edits):
        self.applies += 1
        if self.applies == 2:
            raise WorkspaceError("파일이 바뀜")
        return super().apply_patch(edits)


def test_revision_reapply_failure_stops_as_failed(ws):
    # REVISE_ERROR_PATH: 다시 쓴 재현 테스트는 받아들였지만 수정안을 다시 적용하지 못함 → 실패로 끝낸다
    tools = FailSecondApply(ws, sandbox_backend="none", allow_unsandboxed=True)
    out = _revise(ws, [GOOD], tools=tools)
    assert tools.applies == 2
    assert out["status"] == "failed" and out["stop_reason"] == "수정안 다시 적용 실패: 파일이 바뀜"
    assert _nodes(out)[-1] == "revise_repro" and out["steps"][-1]["valid"] is True


def test_revised_repro_with_more_tests_updates_the_expected_count(ws):
    # REVISE_STATE: 다시 쓴 재현 테스트가 2개이면 test 단계의 기대 통과 수도 2개 늘어야 한다.
    # repro_count를 갱신하지 않으면 '통과한 테스트 수가 맞지 않음'으로 실패한다
    two = {"explanation": "끝 4자리 두 경우", "test_code": IMPORT +
           "def test_mask():\n    assert mask_account('110-123-456789') == '***-***-**6789'\n\n"
           "def test_mask_other():\n    assert mask_account('220-456-123456') == '***-***-**3456'\n"}
    out = _revise(ws, [two])
    assert out["status"] == "unverified_candidate" and out["repro_revised"], out.get("stop_reason")
    assert "test_mask_other" in out["diff"]


def test_later_proposals_see_the_revised_repro_not_the_old_one(ws):
    # REVISE_STATE: 다시 쓴 재현 테스트를 상태(repro_code)에 쓰지 않으면, 다음 수정안 프롬프트에 옛 재현 테스트가 들어간다.
    # 다시 쓴 테스트도 수정 뒤 실패하게 만들어 세 번째 수정안까지 가게 한다
    still_failing = {"explanation": "다시 썼지만 여전히 과함", "test_code": IMPORT +
                     "def test_mask():\n    assert mask_account('110-123-456789') == '***-***-**6789'\n"
                     "    assert mask_account('9999999999') == 'REVISED_MARK'\n"}
    llm = ScriptedLLM({"analyze": [ANALYSIS], "repro": [OVERSPECIFIED], "propose": [FIX, FIX, FIX],
                       "revise_repro": [still_failing]})
    out = run_agent(SYMPTOM, llm, AgentTools(ws, sandbox_backend="none", allow_unsandboxed=True), repro_revision=True)
    assert out["status"] == "failed" and out["repro_revised"]
    third = [m for node, m in llm.calls if node == "propose"][2][1]["content"]
    assert "REVISED_MARK" in third and "== '1234567890'" not in third

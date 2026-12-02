"""Day 10: Agent 그래프 분기 테스트 (가짜 LLM). 툴은 진짜(작업 공간·테스트 실행)를 쓴다.

평가 시나리오 01 작업 공간을 쓰지만 LLM이 없으므로 평가셋으로 프롬프트를 다듬는 일은 일어나지 않는다.
테스트 코드는 이 파일에 고정돼 있어서 격리 없이(allow_unsandboxed) 돌린다. 실제 LLM이 쓴 코드는 bwrap에서만 돈다.
"""
import pytest

from secure_fin_agent.agent.graph import REPRO_PATH, run_agent
from secure_fin_agent.agent.llm import ScriptedLLM
from secure_fin_agent.agent.tools import AgentTools, UnsafeSandbox
from secure_fin_agent.eval import incidents

SYMPTOM = "[정합성 점검 실패] 부가세 합계가 공급가액 합계의 1%에 불과함. 정상은 약 10%."
CAUSE = {"file": "fin_service/tax.py", "function": "VAT_RATE"}
ANALYSIS = {"explanation": "세율 상수가 1%", "root_cause": CAUSE, "files_to_read": ["fin_service/tax.py"]}
GOOD_REPRO = {"explanation": "10% 확인",
              "test_code": "from fin_service.tax import vat_from_supply\n\n"
                           "def test_vat_is_ten_percent():\n    assert vat_from_supply(10000).vat == 1000\n"}
WEAK_REPRO = {"explanation": "통과해 버리는 테스트",
              "test_code": "from fin_service.tax import vat_from_supply\n\ndef test_runs():\n"
                           "    assert vat_from_supply(10000).supply_amount == 10000\n"}
WRONG_REASON_REPRO = {"explanation": "없는 필드를 읽어 실패 (재현 아님)",
                      "test_code": "from fin_service.tax import vat_from_supply\n\ndef test_field():\n"
                                   "    assert vat_from_supply(10000).supply == 10000\n"}
BROKEN_REPRO = {"explanation": "문법 오류", "test_code": "def test_x(:\n    pass\n"}
FIX = {"explanation": "세율 복구", "root_cause": CAUSE,
       "edits": [{"file": "fin_service/tax.py", "find": 'VAT_RATE = Decimal("0.01")',
                  "replace": 'VAT_RATE = Decimal("0.10")'}]}
WRONG = {"explanation": "엉뚱한 수정", "root_cause": CAUSE,
         "edits": [{"file": "fin_service/tax.py", "find": 'VAT_RATE = Decimal("0.01")',
                    "replace": 'VAT_RATE = Decimal("0.02")'}]}
WRONG2 = {**WRONG, "edits": [{**WRONG["edits"][0], "replace": 'VAT_RATE = Decimal("0.03")'}]}
NOT_FOUND = {"explanation": "find가 코드에 없음", "root_cause": CAUSE,
             "edits": [{"file": "fin_service/tax.py", "find": "VAT_RATE=0.01", "replace": "VAT_RATE=0.1"}]}


@pytest.fixture
def ws(tmp_path):
    return incidents.prepare("01", tmp_path / "ws")


def tools(ws):
    return AgentTools(ws, sandbox_backend="none", allow_unsandboxed=True)


def run(ws, script, **kw):
    llm = ScriptedLLM(script)
    return run_agent(SYMPTOM, llm, tools(ws), **kw), llm


def test_happy_path_valid_repro_then_fix(ws):
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [FIX]})
    assert out["status"] == "fixed_candidate" and out["repro_valid"] and out["attempts"] == 1
    assert 'Decimal("0.10")' in out["diff"] and REPRO_PATH in out["diff"]
    assert [s["node"] for s in out["steps"]] == ["gather", "analyze", "read", "repro", "propose", "apply", "test"]
    assert out["totals"]["llm_calls"] == 3
    assert incidents.grade("01", ws)["passed"]  # 숨긴 테스트로도 통과
    # 원인 분석이 고른 파일 원문(줄 번호 없음)이 수정안 프롬프트에 들어간다
    propose_prompt = next(m for node, m in llm.calls if node == "propose")[1]["content"]
    assert 'VAT_RATE = Decimal("0.01")' in propose_prompt and "지금 실패함" in propose_prompt


def test_repro_that_passes_on_buggy_code_is_rejected(ws):
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [WEAK_REPRO], "propose": [FIX]})
    # 재현 없이 기존 테스트만 통과 → '수정 확인'이 아니라 '근거 약한 후보'
    assert out["status"] == "unverified_candidate" and not out["repro_valid"] and out["repro_attempts"] == 2
    second = [m for node, m in llm.calls if node == "repro"][1][1]["content"]
    assert "재현하지 못함" in second                      # 실패 이유를 다시 알려 준다
    assert not (ws / REPRO_PATH).exists()               # 재현 못 한 테스트는 남기지 않는다
    # 살아남음(뮤테이션): 재현 못 한 테스트 코드를 "지금 실패함, 수정 후 통과해야 함"으로 수정안 프롬프트에 넣어도 통과했다
    propose_prompt = next(m for node, m in llm.calls if node == "propose")[1]["content"]
    assert "지금 실패함" not in propose_prompt and "test_runs" not in propose_prompt


def test_repro_failing_for_wrong_reason_is_rejected(ws):
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [WRONG_REASON_REPRO, GOOD_REPRO], "propose": [FIX]})
    assert out["repro_valid"] and out["repro_attempts"] == 2 and out["status"] == "fixed_candidate"
    second = [m for node, m in llm.calls if node == "repro"][1][1]["content"]
    assert "AttributeError" in second and "테스트 자체가 잘못됨" in second


def test_broken_repro_does_not_break_full_test_run(ws):
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [BROKEN_REPRO, GOOD_REPRO], "propose": [FIX]})
    assert out["repro_valid"] and out["repro_attempts"] == 2 and out["status"] == "fixed_candidate"


def test_wrong_fix_then_retry_with_failure_log(ws):
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [WRONG, FIX]})
    assert out["status"] == "fixed_candidate" and out["attempts"] == 2
    second = [m for node, m in llm.calls if node == "propose"][1][1]["content"]
    assert "직전 수정안이 실패함" in second and "test_vat_is_ten_percent" in second  # 실패 로그를 근거로 준다
    # 살아남음(뮤테이션): 실패 로그의 요약·실패 목록을 빼도 통과했다 (테스트 이름은 재현 코드에도 있어서 위 검사로는 구분 안 됨)
    assert "실패: ['" in second and "failed" in second
    assert set(out["test_result"]) == {"status", "summary", "failed", "sandbox"} and out["test_result"]["summary"]


def test_retry_limit_returns_failed_and_reverts(ws):
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [WRONG, WRONG2, NOT_FOUND, FIX]},
                 max_attempts=3)
    assert out["status"] == "failed" and out["attempts"] == 3 and "상한" in out["stop_reason"]
    assert 'VAT_RATE = Decimal("0.01")' in (ws / "fin_service" / "tax.py").read_text()  # 실패한 수정안을 남기지 않음
    assert out["diff"] is None


def test_same_proposal_twice_stops_early(ws):
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [WRONG, WRONG]}, max_attempts=3)
    assert out["status"] == "failed" and "반복" in out["stop_reason"] and out["attempts"] == 2


def test_patch_apply_failure_is_fed_back(ws):
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [NOT_FOUND, FIX]})
    assert out["status"] == "fixed_candidate" and out["attempts"] == 2
    second = [m for node, m in llm.calls if node == "propose"][1][1]["content"]
    assert "수정안 적용 실패" in second and "0번 나옴" in second


def test_repro_reason_not_truncated_by_terminal_width(ws):
    # pytest가 요약 줄을 화면 폭으로 자르면 "AssertionEr..."가 되어 정상 재현이 깨진 테스트로 판정됐다 (PILOT에서 발견)
    long_msg = {"explanation": "긴 메시지", "test_code": "from fin_service.tax import vat_from_supply\n\n"
                "def test_vat_is_ten_percent_with_a_very_long_name_that_pushes_the_summary_line_wide():\n"
                "    r = vat_from_supply(10000)\n"
                "    assert r.vat == 1000, f'부가세가 10%가 아님: 공급가액 10000원에 대해 {r.vat}원 (기대 1000원)'\n"}
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [long_msg], "propose": [FIX]})
    assert out["repro_valid"] and out["repro_attempts"] == 1


def test_unparseable_answers_end_in_failed_not_exception(ws):
    out, _ = run(ws, {"analyze": [None], "repro": [None], "propose": [None]}, max_attempts=2)
    assert out["status"] == "failed" and out["attempts"] == 2 and not out["repro_valid"]
    assert any(s.get("parse_error") for s in out["steps"])
    assert [s["valid"] for s in out["steps"] if s["node"] == "repro"] == [False, False]   # 빈 재현 코드도 기록상 무효


def test_early_exit_fix_is_not_a_candidate(ws):
    # 수정안이 테스트 시작 전에 프로세스를 끝내면 종료 코드 0 → 통과 수 대조로 잡는다 (검토에서 재현)
    exit_fix = {"explanation": "종료", "root_cause": CAUSE,
                "edits": [{"file": "fin_service/tax.py", "find": 'VAT_RATE = Decimal("0.01")',
                           "replace": 'VAT_RATE = Decimal("0.01")\nimport os; os._exit(0)'}]}
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [exit_fix, FIX]})
    assert out["status"] == "fixed_candidate" and out["attempts"] == 2
    second = [m for node, m in llm.calls if node == "propose"][1][1]["content"]
    assert "통과한 테스트 수가 맞지 않음" in second


def test_tool_error_returns_failed_and_reverts(ws):
    from secure_fin_agent.mcp_server.sandbox import SandboxError

    class Broken(AgentTools):
        calls = 0

        def run_tests(self, selectors=None):
            Broken.calls += 1
            if Broken.calls > 2:  # 배포 상태 확인·재현은 통과시키고, 수정 후 테스트에서 샌드박스 오류
                raise SandboxError("bwrap 없음")
            return super().run_tests(selectors)

    out = run_agent(SYMPTOM, ScriptedLLM({"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [FIX]}),
                    Broken(ws, sandbox_backend="none", allow_unsandboxed=True))
    assert out["status"] == "failed" and "도구 오류" in out["stop_reason"]
    assert 'VAT_RATE = Decimal("0.01")' in (ws / "fin_service" / "tax.py").read_text()  # 패치가 남지 않는다
    # 살아남음(뮤테이션): 도구 오류 결과의 repro_valid를 True로, 시도 수를 1로 바꿔도 통과했다
    assert {k: v for k, v in out.items() if k != "stop_reason"} == {
        "status": "failed", "root_cause": None, "explanation": None, "edits": None, "diff": None,
        "repro_valid": False, "repro_attempts": 0, "attempts": 0, "test_result": None, "steps": [], "totals": {}}


def test_agent_refuses_unsandboxed_execution_by_default(ws):
    with pytest.raises(UnsafeSandbox):
        AgentTools(ws, sandbox_backend="none")


def test_agent_cannot_edit_tests_via_proposal(ws):
    cheat = {"explanation": "테스트를 지움", "root_cause": CAUSE,
             "edits": [{"file": "tests/test_tax.py", "find": "def ", "replace": "def _"}]}
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [cheat, FIX]})
    assert out["attempts"] == 2
    second = [m for node, m in llm.calls if node == "propose"][1][1]["content"]
    assert "fin_service/ 아래 .py만" in second


# ── PILOT 작업 공간 (실제 LLM 개발용) ─────────────────────────

def test_pilot_workspace_and_hidden_grade(tmp_path):
    from secure_fin_agent.agent.pilot import grade_pilot, prepare_pilot
    from secure_fin_agent.eval.baseline import PILOT

    ws = prepare_pilot(tmp_path / "ws")
    with pytest.raises(Exception, match="allow_unsandboxed"):
        grade_pilot(ws, sandbox_backend="none")  # 격리 없는 채점은 명시해야 한다
    assert not grade_pilot(ws, sandbox_backend="none", allow_unsandboxed=True)["passed"]  # 버그 상태는 숨긴 테스트에서 실패해야 한다
    edit = PILOT["edits"][0]
    path = ws / edit["file"]
    path.write_text(path.read_text().replace(edit["replace"], edit["find"]))
    graded = grade_pilot(ws, sandbox_backend="none", allow_unsandboxed=True)
    assert graded["passed"] and graded["tests_passed"] == graded["tests_expected"]


# ── 뮤테이션 테스트(Day 10 늦은 검토)에서 살아남은 변형을 잡는 테스트 ─────────

class SpyTools(AgentTools):
    """툴 호출 인자를 남긴다 (검색어가 실제 증상인지 등)."""
    def __post_init__(self):
        super().__post_init__()
        self.searches = []

    def search_code(self, query, k=5):
        self.searches.append(("code", query, k))
        return super().search_code(query, k)

    def search_knowledge(self, query, k=3):
        self.searches.append(("knowledge", query, k))
        return super().search_knowledge(query, k)


def test_each_node_sends_its_schema_and_searches_with_symptom(ws):
    # 살아남음: LLM에 스키마 대신 None을 넘겨도, 검색어를 None으로 바꿔도 통과 (가짜 LLM은 스키마를 보지 않았음)
    from secure_fin_agent.agent import graph

    seen = []
    llm = ScriptedLLM({"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [FIX]})

    def recording(node, messages, schema):
        seen.append((node, schema))
        return llm(node, messages, schema)

    spy = SpyTools(ws, sandbox_backend="none", allow_unsandboxed=True)
    out = run_agent(SYMPTOM, recording, spy)
    assert out["status"] == "fixed_candidate"
    assert seen == [("analyze", graph.ANALYZE_SCHEMA), ("repro", graph.REPRO_SCHEMA), ("propose", graph.PROPOSE_SCHEMA)]
    assert spy.searches == [("code", SYMPTOM, 5), ("knowledge", SYMPTOM, 3)]


def test_retry_prompts_keep_symptom_and_code(ws):
    # 살아남음: 재시도 때 `user +=` 를 `user =` 로 바꿔도 통과 → 재시도 프롬프트에서 증상·코드가 사라진다
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [WRONG_REASON_REPRO, GOOD_REPRO], "propose": [WRONG, FIX]})
    assert out["status"] == "fixed_candidate"
    for node in ("repro", "propose"):
        second = [m for n, m in llm.calls if n == node][1][1]["content"]
        assert SYMPTOM in second and 'VAT_RATE = Decimal("0.01")' in second
        # 살아남음(뮤테이션): 원인 분석 결과를 None으로 넣어도 통과했다
        assert ANALYSIS["explanation"] in second
    # 살아남음(뮤테이션): 직전 수정안을 None으로 넣어도 통과했다 → 같은 수정을 반복하게 된다
    second_propose = [m for n, m in llm.calls if n == "propose"][1][1]["content"]
    assert 'Decimal(\\"0.02\\")' in second_propose


def test_read_node_only_reads_service_files_once_and_caps_count(ws):
    # 살아남음: fin_service/ 제한·중복 제외 조건의 or를 and로 바꿔도, 상한 비교 >=를 >로 바꿔도 통과
    analysis = {**ANALYSIS, "files_to_read": ["fin_service/tax.py", "tests/test_tax.py", 7, "../x.py",
                                             "fin_service/money.py", "fin_service/fx.py", "fin_service/main.py"]}
    out, _ = run(ws, {"analyze": [analysis], "repro": [GOOD_REPRO], "propose": [FIX]})
    read = next(s for s in out["steps"] if s["node"] == "read")
    assert read["files"] == ["fin_service/tax.py", "fin_service/money.py", "fin_service/fx.py"]


def test_read_node_falls_back_to_top_search_hit_file(ws):
    # 원인 분석이 파일을 못 고르면 코드 검색 결과의 '파일' 부분(파일::함수의 앞)을 읽는다
    class FakeSearch:   # 테스트 툴에는 검색 색인이 없다 (search=None → 결과 0개)
        def search_code(self, q, k):
            return {"semantic_matches": [{"id": "fin_service/tax.py::vat_from_supply", "text": "def vat_from_supply"}]}

        def search_knowledge(self, q, k):
            return {}

    analysis = {"explanation": "모름", "root_cause": {"file": "", "function": ""}, "files_to_read": []}
    t = AgentTools(ws, sandbox_backend="none", allow_unsandboxed=True, search=FakeSearch())
    out = run_agent(SYMPTOM, ScriptedLLM({"analyze": [analysis], "repro": [GOOD_REPRO], "propose": [FIX]}), t)
    read = next(s for s in out["steps"] if s["node"] == "read")
    assert read["files"] == ["fin_service/tax.py"]


def test_repro_write_error_is_rejected_and_fed_back(ws):
    # 살아남음: 재현 테스트 쓰기 실패 경로에서 repro_valid를 True로 바꿔도 통과 (이 경로를 지나는 테스트가 없었음)
    huge = {"explanation": "너무 큼", "test_code": "def test_x():\n    assert False\n" + "#" * 30_000}
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [huge, GOOD_REPRO], "propose": [FIX]})
    assert out["repro_attempts"] == 2 and out["repro_valid"] and out["status"] == "fixed_candidate"
    first = next(s for s in out["steps"] if s["node"] == "repro")
    assert first["valid"] is False
    second = [m for n, m in llm.calls if n == "repro"][1][1]["content"]
    assert "직전 재현 테스트의 문제" in second and "너무 큼" in second   # 오류 내용까지 전달 (뮤테이션: str(None)으로 바꿔도 통과했음)


def test_repro_with_passing_and_failing_tests_counts_both(ws):
    # 살아남음: 재현 테스트 수에서 '통과' 개수를 빼도 통과 (재현 테스트가 늘 1개였음) → 기대 통과 수가 틀어진다
    repro = {"explanation": "두 개", "test_code": GOOD_REPRO["test_code"] +
             "\n\ndef test_supply_kept():\n    assert vat_from_supply(10000).supply_amount == 10000\n"}
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [repro], "propose": [FIX]})
    assert out["status"] == "fixed_candidate"
    gather = next(s for s in out["steps"] if s["node"] == "gather")
    test = next(s for s in out["steps"] if s["node"] == "test")
    assert test["expected_count"] == test["passed_count"] == incidents._count(gather["base_summary"], "passed") + 2


def test_default_attempt_limit_is_three(ws):
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [WRONG, WRONG2, NOT_FOUND, FIX]})
    assert out["status"] == "failed" and out["attempts"] == 3


def test_run_record_totals_and_step_flags(ws):
    # 살아남음(뮤테이션): 단계 기록의 토큰 수·valid·ok 값을 바꿔도 통과했다. Day 11 비용 측정과 감사 기록이 이 값을 쓴다
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [WEAK_REPRO], "propose": [NOT_FOUND, FIX]})
    steps = out["steps"]
    calls = sum(s["llm_calls"] for s in steps)
    assert calls == out["totals"]["llm_calls"] == 5                      # 분석 1 + 재현 2 + 수정안 2
    assert out["totals"]["prompt_tokens"] == 10 * calls and out["totals"]["output_tokens"] == 5 * calls
    assert all(s["prompt_tokens"] == 10 and s["output_tokens"] == 5 for s in steps if s["llm_calls"])
    assert [s["valid"] for s in steps if s["node"] == "repro"] == [False, False]
    applies = [s for s in steps if s["node"] == "apply"]
    assert [a["ok"] for a in applies] == [False, True] and applies[0]["error"]
    gather = steps[0]
    assert gather["code_hits"] == [] and gather["knowledge_hits"] == [] and gather["base_status"] == "passed"


def test_result_fields_shown_to_approver(ws):
    # 살아남음(뮤테이션): 결과의 원인·설명·수정 내용·테스트 결과를 None으로 바꿔도, 분석 프롬프트를 None으로 보내도 통과했다.
    # 승인자는 이 값을 보고 승인한다
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [FIX]})
    assert (out["root_cause"], out["explanation"], out["edits"]) == (CAUSE, FIX["explanation"], FIX["edits"])
    assert out["test_result"]["status"] == "passed" and out["test_result"]["sandbox"] == "none"
    analyze_prompt = next(m for node, m in llm.calls if node == "analyze")[1]["content"]
    assert SYMPTOM in analyze_prompt and "fin_service/tax.py" in analyze_prompt


def test_root_cause_falls_back_to_analysis_when_no_proposal(ws):
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [None]}, max_attempts=1)
    assert out["status"] == "failed" and out["root_cause"] == CAUSE and out["edits"] is None


def test_fix_without_valid_repro_expects_only_base_tests(ws):
    # 살아남음(뮤테이션): 재현 테스트 수의 초깃값을 0에서 1로 바꿔도 통과했다 (재현 코드가 한 번도 안 나온 경로가 없었음)
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [None], "propose": [FIX]})
    assert out["status"] == "unverified_candidate" and not out["repro_valid"]
    gather = next(s for s in out["steps"] if s["node"] == "gather")
    test = next(s for s in out["steps"] if s["node"] == "test")
    assert test["expected_count"] == test["passed_count"] == incidents._count(gather["base_summary"], "passed")


def test_repro_without_any_test_function_is_fed_back(ws):
    # 살아남음(뮤테이션): '테스트가 실행되지 못함' 피드백을 None으로 바꿔도 통과했다 (이 분기를 지나는 테스트가 없었음)
    no_tests = {"explanation": "테스트 함수가 없음", "test_code": "from fin_service.tax import vat_from_supply\n\nx = 1\n"}
    out, llm = run(ws, {"analyze": [ANALYSIS], "repro": [no_tests, GOOD_REPRO], "propose": [FIX]})
    assert out["repro_valid"] and out["repro_attempts"] == 2
    second = [m for node, m in llm.calls if node == "repro"][1][1]["content"]
    assert "테스트가 실행되지 못함" in second


def test_same_failed_patch_twice_stops_early(ws):
    # 살아남음(뮤테이션): 적용 실패 때 직전 수정안을 기록하지 않아도 통과했다 → 같은 실패 수정안을 끝까지 반복
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [NOT_FOUND, NOT_FOUND]}, max_attempts=3)
    assert out["status"] == "failed" and "반복" in out["stop_reason"] and out["attempts"] == 2


def test_read_node_reads_root_cause_file_when_no_files_listed(ws):
    # 살아남음(뮤테이션): 원인 위치의 'file' 키를 잘못 읽어도 통과했다 (기존 테스트는 files_to_read에도 같은 파일이 있었음)
    analysis = {**ANALYSIS, "files_to_read": []}
    out, _ = run(ws, {"analyze": [analysis], "repro": [GOOD_REPRO], "propose": [FIX]})
    read = next(s for s in out["steps"] if s["node"] == "read")
    assert read["files"] == ["fin_service/tax.py"]


def test_graph_runs_with_a_small_node_limit(ws, monkeypatch):
    # 살아남음(뮤테이션, 독립 검토 지적): recursion_limit 설정을 지워도 통과했다. 지우면 LangGraph 기본값(10007)이 쓰여
    # 라우팅 버그로 생긴 무한 루프가 사실상 멈추지 않는다 → 실제로 넘긴 상한이 작고 유한한지, 최대 경로는 덮는지 본다
    from secure_fin_agent.agent import graph

    limits = []
    real_build = graph.build_graph

    def spy_build(*a, **kw):
        g = real_build(*a, **kw)
        real_invoke = g.invoke
        g.invoke = lambda state, config=None, **k: limits.append((config or {}).get("recursion_limit")) or \
            real_invoke(state, config, **k)
        return g

    monkeypatch.setattr(graph, "build_graph", spy_build)
    out, _ = run(ws, {"analyze": [ANALYSIS], "repro": [WEAK_REPRO, GOOD_REPRO], "propose": [WRONG, WRONG2, FIX]})
    assert out["status"] == "fixed_candidate" and out["attempts"] == 3 and out["repro_attempts"] == 2   # 가장 긴 경로
    assert limits and limits[0] is not None and len(out["steps"]) < limits[0] <= 50


# ── Day 11 측정 전: 단계 기록과 시간 초과 경로 (뮤테이션 2차의 RUN_RECORD·TIMEOUT_PATH 공백) ─────────

@pytest.fixture
def fixed_clock(monkeypatch):
    # 노드마다 시작·기록에서 perf_counter를 한 번씩 부른다 → 모든 단계가 1.23456초 → 반올림 1.23 (자릿수·부호 변형을 구분)
    import itertools
    import types

    from secure_fin_agent.agent import graph

    clock = itertools.cycle([100.0, 101.23456])
    monkeypatch.setattr(graph, "time", types.SimpleNamespace(perf_counter=lambda: next(clock)))


class TimedLLM(ScriptedLLM):
    """LLM 지연을 0이 아닌 값으로 (llm_seconds 기록을 None·누락과 구분)."""
    def __call__(self, node, messages, schema):
        import dataclasses
        return dataclasses.replace(super().__call__(node, messages, schema), latency_s=0.5)


def _base(node, **extra):
    return {"node": node, "seconds": 1.23, "llm_calls": 0, "prompt_tokens": 0, "output_tokens": 0, **extra}


def _llm(node, tokens=(10, 5), error=None, **extra):
    return {"node": node, "seconds": 1.23, "llm_calls": 1, "prompt_tokens": tokens[0], "output_tokens": tokens[1],
            **extra, "llm_seconds": 0.5, "parse_error": error}


def test_step_records_are_exact(ws, fixed_clock):
    # 살아남음(뮤테이션 2차): 단계 기록의 seconds·llm_seconds·skipped·reply·status·summary·error·키 이름을 바꿔도 통과했다.
    # Day 11 비용·지연 측정이 이 기록을 쓴다 → 단계마다 기록 전체를 대조한다
    huge = {"explanation": "너무 큼", "test_code": "def test_x():\n    assert False\n" + "#" * 30_000}
    analysis = {**ANALYSIS, "files_to_read": ["fin_service/tax.py", "fin_service/nope.py"]}
    llm = TimedLLM({"analyze": [analysis], "repro": [None, huge], "propose": [NOT_FOUND, FIX]})
    out = run_agent(SYMPTOM, llm, tools(ws))
    assert out["status"] == "unverified_candidate"
    steps = out["steps"]
    base = steps[0]["base_summary"]
    apply_error = steps[6]["error"]
    assert apply_error.startswith("edit0: find 문자열이 0번 나옴")
    assert steps == [
        _base("gather", code_hits=[], knowledge_hits=[], base_status="passed", base_summary=base),
        _llm("analyze"),
        _base("read", files=["fin_service/tax.py"], skipped=["fin_service/nope.py: 파일 없음: 'fin_service/nope.py'"]),
        _llm("repro", tokens=(0, 0), error="JSON 오류: 가짜", valid=False),      # 빈 재현 코드: LLM 호출은 기록
        _llm("repro", valid=False),                                             # 쓰기 실패: LLM 호출은 기록
        _llm("propose"),
        _base("apply", ok=False, error=apply_error),
        _llm("propose"),
        _base("apply", ok=True),
        _base("test", status="passed", summary=out["test_result"]["summary"],
              passed_count=incidents._count(base, "passed"), expected_count=incidents._count(base, "passed")),
    ]
    assert out["totals"] == {"llm_calls": 5, "prompt_tokens": 40, "output_tokens": 20,
                             "seconds": sum(s["seconds"] for s in steps)}


def test_repro_record_keeps_reason_and_code_within_limits(ws, fixed_clock):
    # 살아남음(뮤테이션 2차): 재현 기록의 status·reason·test_code와 자르는 길이(500·3000자), 반복 중단 때의 기록을 바꿔도 통과했다
    broken = {"explanation": "assert가 아닌 실패",
              "test_code": "".join(f"def test_e{i}():\n    raise ValueError('z' * 250)\n\n" for i in range(3))}
    long_good = {**GOOD_REPRO, "test_code": GOOD_REPRO["test_code"] + "\n# " + "x" * 3500 + "\n"}
    llm = TimedLLM({"analyze": [ANALYSIS], "repro": [broken, long_good], "propose": [WRONG, WRONG]})
    out = run_agent(SYMPTOM, llm, tools(ws))
    assert out["status"] == "failed" and "반복" in out["stop_reason"]
    first, second = [s for s in out["steps"] if s["node"] == "repro"]
    assert len(first["reason"]) == 500 and first["reason"].startswith("테스트가 기대값 검사(assert)가 아닌 이유로 실패함")
    second_prompt = [m for n, m in llm.calls if n == "repro"][1][1]["content"]
    assert first["reason"] in second_prompt
    assert first == _llm("repro", valid=False, status="failed", reason=first["reason"], test_code=broken["test_code"])
    assert second == _llm("repro", valid=True, status="failed", reason="", test_code=long_good["test_code"][:3000])
    assert out["steps"][-1] == _base("apply", ok=False)        # 반복으로 멈춘 단계도 기록된다


class TimeoutTools(AgentTools):
    """지정한 순번의 run_tests를 샌드박스 시간 초과 결과로 바꾼다 (결과 모양은 sandbox.run_tests와 같게)."""
    def __init__(self, ws, timeout_on: set[str]):
        super().__init__(ws, sandbox_backend="none", allow_unsandboxed=True)
        self.timeout_on, self.seen = timeout_on, []

    def run_tests(self, selectors=None):
        kind = "repro" if selectors == [REPRO_PATH] else "tests"
        self.seen.append(kind)
        key = f"{kind}{self.seen.count(kind)}"
        if key in self.timeout_on:
            return {"status": "timeout", "timeout_s": 120, "sandbox": "none", "unsandboxed": True}
        return super().run_tests(selectors)


def test_repro_timeout_is_fed_back_and_retried(ws):
    # 살아남음(뮤테이션 2차): 시간 초과 결과에는 summary·failed·output_tail이 없다. 그 경로를 지나는 테스트가 없어서
    # 기본값을 바꿔 시간 초과 때 예외가 나도(_tail(None)) 통과했다
    llm = ScriptedLLM({"analyze": [ANALYSIS], "repro": [GOOD_REPRO, GOOD_REPRO], "propose": [FIX]})
    out = run_agent(SYMPTOM, llm, TimeoutTools(ws, {"repro1"}))
    assert out["status"] == "fixed_candidate" and out["repro_attempts"] == 2
    first = next(s for s in out["steps"] if s["node"] == "repro")
    assert (first["valid"], first["status"], first["reason"]) == (False, "timeout", "테스트가 실행되지 못함 (timeout):\n")
    second = [m for n, m in llm.calls if n == "repro"][1][1]["content"]
    assert "## 직전 재현 테스트의 문제\n테스트가 실행되지 못함 (timeout):\n" in second


def test_test_timeout_is_fed_back_as_failure_log(ws):
    fix2 = {**FIX, "edits": [{**FIX["edits"][0], "replace": 'VAT_RATE = Decimal("0.1")'}]}   # 같은 수정안 반복 중단을 피함
    llm = ScriptedLLM({"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [FIX, fix2]})
    out = run_agent(SYMPTOM, llm, TimeoutTools(ws, {"tests2"}))      # tests1 = 배포 상태 확인, tests2 = 첫 수정 후
    assert out["status"] == "fixed_candidate" and out["attempts"] == 2
    tests = [s for s in out["steps"] if s["node"] == "test"]
    assert (tests[0]["status"], tests[0]["summary"]) == ("timeout", None)
    second = [m for n, m in llm.calls if n == "propose"][1][1]["content"]
    assert "실패 내용:\n\n실패: []\n\n" in second            # 요약·실패 목록·출력 꼬리가 없을 때의 실패 로그


# ── Day 23: 뮤테이션 3차(Day 18)에서 남긴 공백 중 안전 관련 (판정표 eval/mutation/verdicts-day18.yaml의 사유 코드) ──

def test_apply_failure_clears_the_previous_attempts_test_result(ws):
    # STALE_TEST_RESULT: 1차 수정안은 적용·테스트 실패, 2차 수정안은 적용 실패로 끝난다.
    # 앞 시도의 테스트 결과가 남으면 승인자가 마지막 수정안의 결과로 오해한다
    llm = ScriptedLLM({"analyze": [ANALYSIS], "repro": [GOOD_REPRO], "propose": [WRONG, NOT_FOUND]})
    out = run_agent(SYMPTOM, llm, tools(ws), max_attempts=2)
    assert out["status"] == "failed" and out["attempts"] == 2
    assert [s["node"] for s in out["steps"]].count("test") == 1                # 1차 수정안은 테스트까지 갔다
    assert out["test_result"] is None

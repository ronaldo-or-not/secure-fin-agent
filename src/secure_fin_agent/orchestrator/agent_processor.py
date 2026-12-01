"""워커 ↔ Agent 연결 (Day 12). 워커의 처리 함수(processor) 자리에 Agent를 넣는다.

Day 12에는 worker.py·store.py·states.py가 뮤테이션 결과에 해시로 고정돼 있어 처리 함수와 생성자 인자만으로 연결했다.
Day 17에 하트비트·빠른 재시도를 worker.py에 넣었다 (아래는 Day 12 상태이고, Day 17 변경을 화살표로 덧붙임).

재시도 두 겹을 나눈다
- Agent 재시도(수정안 최대 3회): 수정안이 테스트를 통과하지 못할 때. Agent 안에서 끝난다
- 워커 재시도(시도 3회): 도구·인프라 오류(LLM 연결 끊김, 샌드박스 없음 등). 처리 함수가 예외를 던지면 워커가 확인(ACK)하지 않고
  회수 대기(claim_idle_ms, 기본 15분)가 지난 뒤 워커가 다시 가져간다. 그래서 도구 오류가 계속되면 '실패'까지 약 45분 걸린다
  (Day 12 검토) → Day 17: 같은 워커가 실패 시점부터 1분(retry_idle_ms) 뒤 다시 시도. 도구 오류가 계속되면 약 3분 뒤 실패
- Agent가 끝까지 수정안을 못 찾은 것(failed)은 다시 돌려도 같은 일을 반복할 뿐이다 → 워커 재시도로 넘기지 않고 바로 '실패'(사람이 직접).
  워커의 다음 전이(→ 검증 대기)는 상태 전이 규칙이 거부하고, 워커는 확인만 한다 (worker.py의 '결과 반영 충돌' 경로)
  → 중첩되면 3 × 3 = 9번 수정안을 만들 수 있었다. 이렇게 나누면 수정안은 장애당 최대 3번이다.
  예외: run_agent는 LLM 연결뿐 아니라 수정 시도 뒤의 예외(예: 그래프 단계 상한)도 '도구 오류'로 돌려준다. 이때는 워커가 처음부터
  다시 돌리므로 최대 9번까지 갈 수 있다

회수 대기(claim_idle_ms): 워커 기본값 15분. Day 11 측정에서 Agent 한 건이 가장 오래 걸린 시간은 87초
(data/eval/agent_v2, 33건) → 처리 중 하트비트 없이 기본값을 쓰고, 실행기는 워커 하나로 돌린다.
주의: LLM 호출 하나의 시간 제한(llm.ollama timeout 900초)이 회수 대기(15분)와 같다. 응답이 느려지면 한 건이 15분을 넘을 수 있고,
워커가 둘 이상이면 처리 중인 장애를 다른 워커가 회수해 두 번 처리할 수 있었다 → Day 17: 처리 중 20초마다 하트비트, 회수 대기 3분,
처리 시간 상한 30분(넘으면 하트비트를 멈춰 다른 워커가 회수).

Day 13 가드레일
- 툴 호출 정책 계층: ollama_runner가 AgentTools 대신 GuardedTools(agent/policy.py)를 쓴다. 거부한 호출은 결과의 policy_denied로
- 수정안 검사: summarize가 최종 diff를 diff_check.warnings로 검사해 warnings로 남긴다 (승인 요청 메시지에 표시)
- 감사 로그: 처리 시작 때 지금까지의 이력(접수·분석 중)을 봉인한다. 처리 뒤 이력은 실행기가 run_once 뒤에 봉인한다 (runner.py)

작업 공간: 실제 운영이라면 배포된 커밋을 체크아웃한다. 이 저장소의 시연에서는 장애 알림의 details.scenario로
'배포 상태' 작업 공간을 만든다 (PILOT 또는 장애 시나리오, 숨긴 테스트는 빠짐).
"""
from __future__ import annotations

import logging
import tempfile
from collections.abc import Callable
from pathlib import Path

from secure_fin_agent.orchestrator import diff_check
from secure_fin_agent.orchestrator.states import State
from secure_fin_agent.orchestrator.store import IncidentStore

log = logging.getLogger(__name__)

MAX_DIFF_CHARS = 6000
MAX_TRACEBACK = 1500
WorkspaceFactory = Callable[[dict, Path], Path]          # (장애, 임시 폴더) → 작업 공간
AgentRunner = Callable[..., dict]   # (증상, 작업 공간, 수정 재시도 상한, expected_error=알림 예외 종류) → run_agent 결과


class AgentToolError(Exception):
    """Agent가 도구·인프라 오류로 끝남 → 워커가 다시 시도할 일."""


class NoWorkspace(Exception):
    """이 장애에 맞는 배포 코드를 찾지 못함 → 다시 시도해도 같다."""


def symptom_of(incident: dict) -> str:
    p = incident["payload"]
    lines = [p.get("message") or "(메시지 없음)", "",
             f"- 서비스: {p.get('service')}", f"- 엔드포인트: {p.get('endpoint')}", f"- 오류 종류: {p.get('error_type')}",
             f"- 심각도: {p.get('severity')}"]
    for key, label in (("deploy_version", "배포 버전"), ("team", "담당 팀")):
        if (p.get("details") or {}).get(key):
            lines.append(f"- {label}: {p['details'][key]}")
    if incident.get("duplicates"):
        lines.append(f"- 같은 알림 반복: {incident['duplicates']}회")
    tb = str((p.get("details") or {}).get("traceback") or "")[-MAX_TRACEBACK:]
    if tb:   # Day 14: 운영 서비스 알림의 스택 트레이스 끝부분 (n8n이 details로 옮김). 요청 내용이 섞일 수 있는 바깥 글이다
        lines += ["", "## 스택 트레이스 (끝부분, 알림 원문)", "```", tb.replace("```", "'''"), "```"]
    return "\n".join(lines)


def summarize(result: dict) -> dict:
    """승인 요청에 필요한 것만 남긴다 (단계 기록 전체는 크다)."""
    gather = next((s for s in result.get("steps", []) if s.get("node") == "gather"), {})
    diff = result.get("diff") or ""
    return {
        "agent_status": result.get("status"),
        "weak_evidence": result.get("status") == "unverified_candidate",   # 유효한 재현 테스트 없이 통과 → "근거 약함"
        "stop_reason": result.get("stop_reason"),
        "root_cause": result.get("root_cause"),
        "explanation": result.get("explanation"),
        "diff": diff[:MAX_DIFF_CHARS], "diff_truncated": len(diff) > MAX_DIFF_CHARS,
        "test_result": result.get("test_result"),
        "repro_valid": result.get("repro_valid"),
        "attempts": result.get("attempts"),
        "evidence": {"code": gather.get("code_hits", []), "knowledge": gather.get("knowledge_hits", [])},
        "warnings": diff_check.warnings(diff),                               # 잘리기 전 전체 diff로 검사
        "policy_denied": result.get("policy_denied", []),
        "totals": result.get("totals", {}),
    }


def make_processor(store: IncidentStore, name: str, prepare: WorkspaceFactory, run: AgentRunner,
                   max_attempts: int = 3, seal: Callable[[str], object] | None = None) -> Callable[[dict], dict]:
    def process(incident: dict) -> dict:
        if seal is not None:
            seal(incident["id"])
        try:
            with tempfile.TemporaryDirectory(prefix="sfa-incident-") as tmp:
                ws = prepare(incident, Path(tmp))
                deployed_head = _git_head(ws)   # 수정안을 만든 배포 커밋: 결과(→ 결정 영수증)에 묶여 배포 담당이 대조한다
                # 알림의 예외 종류: 그 예외로 서비스 코드 안에서 실패하는 재현 테스트도 유효 (Day 15, graph.py)
                result = run(symptom_of(incident), ws, max_attempts, expected_error=incident["payload"].get("error_type"))
        except NoWorkspace as e:
            summary = {"agent_status": "failed", "stop_reason": f"작업 공간 없음: {e}"}
            store.transition(incident["id"], State.FAILED, name, summary["stop_reason"], result=summary)
            return summary
        if str(result.get("stop_reason") or "").startswith("도구 오류"):
            raise AgentToolError(result["stop_reason"])
        summary = summarize(result)
        if deployed_head:
            summary["deployed_head"] = deployed_head
        if result.get("status") == "failed":
            store.transition(incident["id"], State.FAILED, name, f"Agent 수정안 없음: {result.get('stop_reason')}",
                             result=summary)
        return summary

    return process


def _git_head(ws: Path) -> str | None:
    import subprocess
    out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws, capture_output=True, text=True, check=False)
    return out.stdout.strip() or None


def deployed_workspace(deployed: Path, service: str = "fin-service") -> WorkspaceFactory:
    """Day 14: 운영 중인 배포 저장소의 지금 HEAD를 복제한 작업 공간. 어느 코드를 쓸지는 실행기 설정으로 정한다
    (알림의 details.scenario는 알림을 보내는 쪽이 정하는 값이고 실제 알림에는 없다)."""
    def prepare(incident: dict, tmp: Path) -> Path:
        from secure_fin_agent.e2e.scenario import clone_deployed
        if incident["payload"].get("service") != service:   # 다른 서비스 장애를 이 저장소로 고치지 않는다 (검토 지적)
            raise NoWorkspace(f"배포 저장소는 {service}용 ({incident['payload'].get('service')!r})")
        return clone_deployed(deployed, tmp / "ws")
    return prepare


def demo_workspace(incident: dict, tmp: Path) -> Path:
    """시연용: details.scenario로 '배포 상태' 작업 공간을 만든다."""
    from secure_fin_agent.eval import incidents

    scenario = str((incident["payload"].get("details") or {}).get("scenario") or "")
    if scenario == "pilot":
        from secure_fin_agent.agent.pilot import prepare_pilot
        return prepare_pilot(tmp / "ws")
    if scenario in incidents.load_scenarios():
        return incidents.prepare(scenario, tmp / "ws")
    raise NoWorkspace(f"details.scenario가 없거나 모름 ({scenario!r})")


def ollama_runner(host: str, retrieval: str = "vector") -> AgentRunner:
    def run(symptom: str, ws: Path, max_attempts: int, expected_error: str | None = None) -> dict:
        from secure_fin_agent.agent.graph import run_agent
        from secure_fin_agent.agent.llm import ollama
        from secure_fin_agent.agent.policy import GuardedTools
        from secure_fin_agent.agent.run import build_search

        index, _ = build_search(ws, retrieval)
        tools = GuardedTools(ws, search=index, sandbox_backend="bwrap")
        result = run_agent(symptom, ollama(host), tools, max_attempts=max_attempts, expected_error=expected_error)
        result["policy_denied"] = [d.as_dict() for d in tools.decisions if not d.allowed]
        return result

    return run

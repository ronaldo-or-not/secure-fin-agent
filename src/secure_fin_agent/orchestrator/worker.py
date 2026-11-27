"""장애 큐 워커. 스트림에서 장애를 꺼내 처리한다 (Day 10의 Agent가 processor 자리에 들어간다).

- 소비자 그룹(workers)으로 읽는다. 처리가 끝나야 확인(XACK)한다
- 워커가 처리 중에 죽으면 메시지는 확인되지 않은 채 남는다 → 다른 워커가 claim_idle_ms 뒤에 회수(XAUTOCLAIM)해 다시 처리
- 같은 장애를 max_attempts번 넘게 시도하면 실패로 두고 사람에게 넘긴다 (무한 재시도 방지)

Day 9 검토에서 재현된 문제와 수정
- 상태를 '검증 대기'로 바꾼 뒤 확인(XACK) 직전에 워커가 죽으면, 회수한 워커가 '분석 중'으로 바꾸려다 InvalidTransition으로 죽었다.
  메시지는 영영 확인되지 않고 회수하는 워커마다 죽었다 (처리를 막는 메시지)
  → 회수한 메시지의 장애가 이미 워커 단계를 지났거나 없으면 처리하지 않고 확인만 한다. 전이 충돌도 워커를 죽이지 않는다
- 회수 대기 60초는 Agent 처리(수십 초~수 분)보다 짧아서 처리 중인 장애를 다른 워커가 가져갈 수 있었다 → 기본 15분.
  처리 중 하트비트(대기 시간 갱신)는 워커 ↔ Agent 연결 때 넣는다 (Day 12)
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from secure_fin_agent.orchestrator.states import WORKER_STATES, InvalidTransition, State
from secure_fin_agent.orchestrator.store import GROUP, STREAM, IncidentStore

log = logging.getLogger(__name__)
Processor = Callable[[dict], dict]


class Worker:
    def __init__(self, store: IncidentStore, name: str, processor: Processor, max_attempts: int = 3,
                 claim_idle_ms: int = 15 * 60_000):
        self.store, self.name, self.processor = store, name, processor
        self.max_attempts, self.claim_idle_ms = max_attempts, claim_idle_ms
        store.ensure_group()

    def _messages(self, block_ms: int) -> list[tuple[str, dict]]:
        # 1) 다른 워커가 잡고 오래 확인하지 못한 메시지(워커가 죽은 경우)부터 회수
        _, claimed, _ = self.store.r.xautoclaim(STREAM, GROUP, self.name, min_idle_time=self.claim_idle_ms,
                                               start_id="0-0", count=1)
        if claimed:
            return claimed
        # 2) 새 메시지
        got = self.store.r.xreadgroup(GROUP, self.name, {STREAM: ">"}, count=1, block=block_ms)
        return got[0][1] if got else []

    def _ack(self, msg_id: str) -> None:
        self.store.r.xack(STREAM, GROUP, msg_id)

    def run_once(self, block_ms: int = 1000) -> str | None:
        """메시지 하나를 처리하고 장애 id를 돌려준다. 처리할 것이 없으면 None."""
        for msg_id, fields in self._messages(block_ms):
            incident_id = (fields or {}).get("id", "")
            state = self.store.state(incident_id)
            if state is None or state not in WORKER_STATES:
                # 장애 기록이 없거나 이미 워커 단계를 지남 (확인 직전에 죽은 경우·사람이 이미 결정한 경우) → 확인만
                log.info("이미 처리됐거나 없는 장애 %s (%s): 확인만 함", incident_id, state)
                self._ack(msg_id)
                return incident_id or None
            attempts = self.store.r.hincrby(f"incident:{incident_id}", "attempts", 1)
            try:
                if attempts > self.max_attempts:
                    self.store.transition(incident_id, State.FAILED, self.name, f"시도 {attempts - 1}회 초과")
                    self._ack(msg_id)
                    return incident_id
                self.store.transition(incident_id, State.ANALYZING, self.name, f"시도 {attempts}")
            except (InvalidTransition, KeyError) as e:
                # 그 사이 다른 워커·사람이 상태를 바꿈 → 이 메시지로 할 일은 없다
                log.info("전이 충돌 %s: %s → 확인만 함", incident_id, e)
                self._ack(msg_id)
                return incident_id
            try:
                result = self.processor(self.store.get(incident_id))
            except Exception as e:  # noqa: BLE001 — 확인하지 않고 남겨 두면 다른 워커가 다시 시도한다
                log.warning("처리 실패 %s: %s", incident_id, e)
                self.store.note(incident_id, self.name, f"처리 실패 ({type(e).__name__}), 다른 워커가 다시 시도")
                return incident_id
            try:
                self.store.transition(incident_id, State.AWAITING_VERIFICATION, self.name, "분석 완료", result=result)
            except (InvalidTransition, KeyError) as e:
                log.info("결과 반영 충돌 %s: %s (다른 워커가 먼저 끝냄)", incident_id, e)
            self._ack(msg_id)
            return incident_id
        return None

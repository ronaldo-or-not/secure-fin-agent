"""장애 큐 워커. 스트림에서 장애를 꺼내 처리한다 (Day 10에 Agent가 processor 자리에 들어간다).

- 소비자 그룹(workers)으로 읽는다. 처리가 끝나야 확인(XACK)한다
- 워커가 처리 중에 죽으면 메시지는 확인되지 않은 채 남는다 → 다른 워커가 claim_idle_ms 뒤에 회수(XAUTOCLAIM)해 다시 처리
- 같은 장애를 max_attempts번 넘게 시도하면 실패로 두고 사람에게 넘긴다 (무한 재시도 방지)
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from secure_fin_agent.orchestrator.states import State
from secure_fin_agent.orchestrator.store import GROUP, STREAM, IncidentStore

log = logging.getLogger(__name__)
Processor = Callable[[dict], dict]


class Worker:
    def __init__(self, store: IncidentStore, name: str, processor: Processor, max_attempts: int = 3,
                 claim_idle_ms: int = 60_000):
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

    def run_once(self, block_ms: int = 1000) -> str | None:
        """메시지 하나를 처리하고 장애 id를 돌려준다. 처리할 것이 없으면 None."""
        for msg_id, fields in self._messages(block_ms):
            incident_id = fields["id"]
            attempts = self.store.r.hincrby(f"incident:{incident_id}", "attempts", 1)
            if attempts > self.max_attempts:
                self.store.transition(incident_id, State.FAILED, self.name, f"시도 {attempts - 1}회 초과")
                self.store.r.xack(STREAM, GROUP, msg_id)
                return incident_id
            self.store.transition(incident_id, State.ANALYZING, self.name, f"시도 {attempts}")
            try:
                result = self.processor(self.store.get(incident_id))
            except Exception as e:  # noqa: BLE001 — 확인하지 않고 남겨 두면 다른 워커가 다시 시도한다
                log.warning("처리 실패 %s: %s", incident_id, e)
                self.store.note(incident_id, self.name, f"처리 실패 ({type(e).__name__}), 다른 워커가 다시 시도")
                return incident_id
            self.store.transition(incident_id, State.AWAITING_VERIFICATION, self.name, "분석 완료", result=result)
            self.store.r.xack(STREAM, GROUP, msg_id)
            return incident_id
        return None

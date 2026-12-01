"""장애 큐 워커. 스트림에서 장애를 꺼내 처리한다 (Day 10의 Agent가 processor 자리에 들어간다).

- 소비자 그룹(workers)으로 읽는다. 처리가 끝나야 확인(XACK)한다
- 워커가 처리 중에 죽으면 메시지는 확인되지 않은 채 남는다 → 다른 워커가 claim_idle_ms 뒤에 회수(XAUTOCLAIM)해 다시 처리
- 같은 장애를 max_attempts번 넘게 시도하면 실패로 두고 사람에게 넘긴다 (무한 재시도 방지)

Day 9 검토에서 재현된 문제와 수정
- 상태를 '검증 대기'로 바꾼 뒤 확인(XACK) 직전에 워커가 죽으면, 회수한 워커가 '분석 중'으로 바꾸려다 InvalidTransition으로 죽었다.
  메시지는 영영 확인되지 않고 회수하는 워커마다 죽었다 (처리를 막는 메시지)
  → 회수한 메시지의 장애가 이미 워커 단계를 지났거나 없으면 처리하지 않고 확인만 한다. 전이 충돌도 워커를 죽이지 않는다
- 회수 대기 60초는 Agent 처리(수십 초~수 분)보다 짧아서 처리 중인 장애를 다른 워커가 가져갈 수 있었다 → 기본 15분 (Day 9)

Day 17: 하트비트와 빠른 재시도
- 처리 중에는 heartbeat_s마다 메시지를 자기에게 다시 claim해 대기 시간을 0으로 돌린다 → 처리가 길어도 다른 워커가 가져가지 않는다.
  그래서 회수 대기를 3분으로 줄였다 (죽은 워커의 장애를 15분이 아니라 3분 뒤에 회수). 처리가 max_processing_s를 넘으면 하트비트를
  멈춘다 (멈춘 처리 함수가 장애를 영원히 잡고 있지 않게). 하트비트 전에 메시지가 아직 자기 것인지 확인한다 (다른 워커가 회수했으면 멈춤)
- 처리 함수가 예외를 던지면(도구·인프라 오류) 같은 워커가 실패 시점부터 retry_idle_ms(1분) 뒤에 다시 시도한다.
  예전에는 회수 대기(15분)를 기다려 실패까지 약 45분이었다 (Day 12 검토)
- 하트비트의 claim은 대기 시간이 하트비트 간격의 절반 이상일 때만 된다 → 다른 워커가 방금 회수한 메시지는 되가져오지 않는다
- 한계: 같은 이름의 워커를 두 프로세스로 띄우면 서로의 메시지를 자기 것으로 본다 (워커 이름은 프로세스마다 달라야 한다)
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import redis

from secure_fin_agent.orchestrator.states import WORKER_STATES, InvalidTransition, State
from secure_fin_agent.orchestrator.store import GROUP, STREAM, Conflict, IncidentStore

log = logging.getLogger(__name__)
Processor = Callable[[dict], dict]


class Worker:
    def __init__(self, store: IncidentStore, name: str, processor: Processor, max_attempts: int = 3,
                 claim_idle_ms: int = 3 * 60_000, heartbeat_s: float = 20.0, max_processing_s: float = 30 * 60,
                 retry_idle_ms: int = 60_000):
        if heartbeat_s * 1000 * 3 > claim_idle_ms > 0:
            raise ValueError("하트비트 간격은 회수 대기의 1/3 이하여야 한다 (한두 번 늦어도 회수되지 않게)")
        if heartbeat_s * 1000 * 2 > retry_idle_ms:
            # 재시도 경로는 '자기 이름의 오래된 메시지'를 잡는다. 하트비트 간격보다 짧으면 처리 중인 자기 메시지를 잡을 수 있다
            raise ValueError("재시도 대기는 하트비트 간격의 2배 이상이어야 한다")
        self.store, self.name, self.processor = store, name, processor
        self.max_attempts, self.claim_idle_ms = max_attempts, claim_idle_ms
        self.heartbeat_s, self.max_processing_s, self.retry_idle_ms = heartbeat_s, max_processing_s, retry_idle_ms
        store.ensure_group()

    def _touch(self, msg_id: str, min_idle_ms: int) -> bool:
        """메시지를 자기에게 다시 claim해 대기 시간을 0으로 돌린다. 대기 시간이 min_idle_ms보다 짧으면 claim되지 않는다.

        다른 워커가 방금 회수한 메시지는 대기 시간이 0에 가깝다 → min_idle_ms를 주면 되가져오지 않는다
        (Day 17 검토: '자기 것인지 확인 → claim' 두 단계 사이에 회수가 끼면 되가져와 두 워커가 같은 장애를 처리했다).
        """
        return bool(self.store.r.xclaim(STREAM, GROUP, self.name, min_idle_ms, [msg_id], justid=True))

    @contextmanager
    def _heartbeat(self, msg_id: str) -> Iterator[None]:
        stop = threading.Event()

        def beat() -> None:
            deadline = time.monotonic() + self.max_processing_s
            while not stop.wait(self.heartbeat_s):
                if time.monotonic() > deadline:
                    log.warning("처리 시간 상한(%ss) 초과 %s: 하트비트 멈춤 → 다른 워커가 회수할 수 있음", self.max_processing_s, msg_id)
                    return
                try:
                    if not self._touch(msg_id, int(self.heartbeat_s * 500)):
                        log.warning("메시지 %s를 다른 워커가 회수함: 하트비트 멈춤", msg_id)
                        return
                except Exception as e:  # noqa: BLE001 — 하트비트 실패는 처리를 멈추지 않는다 (스레드가 조용히 죽지 않게, 검토)
                    log.warning("하트비트 실패 %s: %s", msg_id, e)

        t = threading.Thread(target=beat, name=f"heartbeat-{self.name}", daemon=True)
        t.start()
        try:
            yield
        finally:
            stop.set()
            t.join(timeout=5)

    def _messages(self, block_ms: int) -> list[tuple[str, dict]]:
        # 0) 자기가 잡았다가 처리 실패로 남긴 메시지: retry_idle_ms 뒤 바로 다시 시도 (회수 대기를 기다리지 않음)
        mine = self.store.r.xpending_range(STREAM, GROUP, "-", "+", 1, consumername=self.name, idle=self.retry_idle_ms)
        if mine:
            got = self.store.r.xclaim(STREAM, GROUP, self.name, self.retry_idle_ms, [mine[0]["message_id"]])
            if got:
                return got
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
                with self._heartbeat(msg_id):
                    result = self.processor(self.store.get(incident_id))
            except Exception as e:  # noqa: BLE001 — 확인하지 않고 남겨 두면 retry_idle_ms 뒤 다시 시도한다
                log.warning("처리 실패 %s: %s", incident_id, e)
                try:
                    self.store.note(incident_id, self.name, f"처리 실패 ({type(e).__name__}), 다시 시도 예정",
                                    only_in=WORKER_STATES)
                    # 재시도 대기를 실패 시점부터 잰다. 하트비트가 마지막으로 돌린 시점부터 재면 처리가 길었을 때
                    # 곧바로 다시 시도해 시도 횟수를 연달아 써 버린다 (Day 17 검토에서 재현: 시도 간격 8ms)
                    self._touch(msg_id, 0)
                except (redis.RedisError, Conflict) as err:   # 확인하지 않은 메시지는 회수 대기 뒤 다시 시도된다
                    log.warning("실패 기록 중 오류 %s: %s", incident_id, err)
                return incident_id
            try:
                self.store.transition(incident_id, State.AWAITING_VERIFICATION, self.name, "분석 완료", result=result)
            except (InvalidTransition, KeyError) as e:
                log.info("결과 반영 충돌 %s: %s (다른 워커가 먼저 끝냄)", incident_id, e)
            self._ack(msg_id)
            return incident_id
        return None

"""장애 저장소 (Redis). 접수·중복 제거·상태 전이·이력.

키
- incident:{id}          해시: state, payload(JSON), created_at, attempts, duplicates, result(JSON), recurrence_of
- incident:{id}:history  리스트: 상태 전이 이력 (시각, 이전, 다음, 주체, 메모)
- dedupe:{지문}          같은 장애의 첫 접수 id (TTL 동안)
- 스트림 incidents       처리할 장애 id (워커 소비자 그룹 workers, 길이 상한)

중복 판단: 서비스 + 오류 종류 + 엔드포인트(경로 속 숫자는 #) + 메시지(숫자는 #)의 지문이 같으면 같은 장애로 본다.
trace_id·시각처럼 알림마다 달라지는 값은 지문에 넣지 않는다. 상태 코드처럼 숫자로 구분해야 하는 값은 error_type에 넣는다
(예: "HTTP500"). 메시지 속 숫자는 구분에 쓰지 않는다.

같은 지문이라도 이전 장애가 이미 끝났으면(반영·반려·실패) 재발로 보고 새 장애를 만든다 (recurrence_of로 연결).
더 높은 심각도로 다시 오면 기존 장애의 심각도를 올린다.

Day 9 검토에서 재현된 문제와 수정
- 접수가 원자적이지 않았다: SET NX와 장애 생성 사이에 두 번째 접수가 끼어들면 같은 알림이 둘로 접수됐다
  → 지문 확인부터 장애 생성·큐 적재까지 WATCH/MULTI 트랜잭션 하나로 묶는다 (중간에 죽어도 반쯤 접수된 상태가 없다)
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

import redis

from secure_fin_agent.orchestrator.states import TERMINAL, State, check

STREAM = "incidents"
GROUP = "workers"
DEDUPE_TTL_S = 600
STREAM_MAXLEN = 10_000
MAX_WATCH_RETRIES = 50
SEVERITY_RANK = {"low": 0, "warning": 1, "medium": 2, "high": 3, "critical": 4}
ID_RE = re.compile(r"^[0-9a-f]{12}$")


class Conflict(Exception):
    """WATCH 재시도를 상한까지 했는데도 계속 경합 (비정상적인 부하)."""


def _now() -> str:
    return datetime.now(UTC).isoformat()


def fingerprint(payload: dict) -> str:
    # 필드를 JSON 배열로 직렬화한다: 구분자 이어 붙이기는 'a|b','c'와 'a','b|c'가 같은 지문이 됐다 (검토 지적)
    fields = [str(payload.get("service", "")), str(payload.get("error_type", "")),
              re.sub(r"/\d+(?=/|$)", "/#", str(payload.get("endpoint", ""))),
              re.sub(r"\d+", "#", str(payload.get("message", "")))]
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()[:32]


def _history(at_from: str | None, to: str, actor: str, note: str = "") -> str:
    return json.dumps({"at": _now(), "from": at_from, "to": to, "actor": actor, "note": note}, ensure_ascii=False)


class IncidentStore:
    def __init__(self, client: redis.Redis):
        self.r = client
        # 테스트용: 트랜잭션 커밋 직전에 부르는 함수. 경합을 결정적으로 재현하는 데 쓴다 (스레드 타이밍에 기대지 않음)
        self._before_commit: Callable[[str], None] | None = None

    def _hook(self, where: str) -> None:
        if self._before_commit is not None:
            self._before_commit(where)

    def ensure_group(self) -> None:
        try:
            self.r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except redis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    def create(self, payload: dict) -> tuple[str, bool]:
        """장애를 접수한다. (id, 새로 만들었는지). 같은 지문의 진행 중인 장애가 있으면 그 id를 돌려준다."""
        fp = fingerprint(payload)
        dkey = f"dedupe:{fp}"
        with self.r.pipeline() as pipe:
            for _ in range(MAX_WATCH_RETRIES):
                try:
                    pipe.watch(dkey)
                    existing = pipe.get(dkey)
                    recurrence_of = None
                    if existing:
                        pipe.watch(f"incident:{existing}")
                        state = pipe.hget(f"incident:{existing}", "state")
                        if state is not None and State(state) not in TERMINAL:
                            self._hook("duplicate")
                            pipe.multi()
                            pipe.hincrby(f"incident:{existing}", "duplicates", 1)
                            self._escalate(pipe, existing, payload)
                            pipe.execute()
                            return existing, False
                        if state is not None:
                            recurrence_of = existing  # 끝난 장애가 다시 발생 → 새 장애
                    new_id = uuid.uuid4().hex[:12]
                    self._hook("create")
                    pipe.multi()
                    pipe.set(dkey, new_id, ex=DEDUPE_TTL_S)
                    fields = {"state": State.RECEIVED.value, "payload": json.dumps(payload, ensure_ascii=False),
                              "fingerprint": fp, "created_at": _now(), "attempts": 0, "duplicates": 0}
                    if recurrence_of:
                        fields["recurrence_of"] = recurrence_of
                    pipe.hset(f"incident:{new_id}", mapping=fields)
                    pipe.rpush(f"incident:{new_id}:history",
                               _history(None, "received", "intake", f"재발 (이전 {recurrence_of})" if recurrence_of else ""))
                    pipe.xadd(STREAM, {"id": new_id}, maxlen=STREAM_MAXLEN, approximate=True)
                    pipe.execute()
                    return new_id, True
                except redis.WatchError:
                    continue
        raise Conflict(f"접수 경합이 {MAX_WATCH_RETRIES}회 반복됨")

    def _escalate(self, pipe, incident_id: str, payload: dict) -> None:
        """더 높은 심각도로 다시 오면 기존 장애의 심각도를 올린다 (pipe는 MULTI 상태)."""
        current = json.loads(self.r.hget(f"incident:{incident_id}", "payload") or "{}")
        old, new = current.get("severity", "high"), payload.get("severity", "high")
        if SEVERITY_RANK.get(new, 0) > SEVERITY_RANK.get(old, 0):
            current["severity"] = new
            pipe.hset(f"incident:{incident_id}", "payload", json.dumps(current, ensure_ascii=False))
            pipe.rpush(f"incident:{incident_id}:history",
                       json.dumps({"at": _now(), "from": None, "to": None, "actor": "intake",
                                   "note": f"심각도 상승 {old} → {new}"}, ensure_ascii=False))

    def state(self, incident_id: str) -> State | None:
        s = self.r.hget(f"incident:{incident_id}", "state")
        return State(s) if s is not None else None

    def get(self, incident_id: str) -> dict | None:
        if not ID_RE.match(incident_id or ""):
            return None
        data = self.r.hgetall(f"incident:{incident_id}")
        if not data:
            return None
        history = [json.loads(h) for h in self.r.lrange(f"incident:{incident_id}:history", 0, -1)]
        return {"id": incident_id, "state": data["state"], "payload": json.loads(data["payload"]),
                "created_at": data["created_at"], "attempts": int(data["attempts"]),
                "duplicates": int(data["duplicates"]), "recurrence_of": data.get("recurrence_of"),
                "result": json.loads(data["result"]) if "result" in data else None, "history": history}

    def note(self, incident_id: str, actor: str, note: str, only_in: frozenset[State] | None = None) -> bool:
        """상태는 그대로 두고 이력에만 남긴다 (예: 처리 실패 후 재시도 대기). 남겼으면 True.

        상태 읽기와 이력 쓰기를 한 트랜잭션으로 한다 (Day 17). 예전에는 두 단계라 그 사이 전이가 끼면 낡은 상태의 메모가 남았고
        (Day 13 검토), 결정 상태의 메모는 감사 검사가 위조로 판정한다. only_in을 주면 지금 상태가 그 안일 때만 남긴다.
        """
        key = f"incident:{incident_id}"
        with self.r.pipeline() as pipe:
            for _ in range(MAX_WATCH_RETRIES):
                try:
                    pipe.watch(key)
                    state = pipe.hget(key, "state")
                    if state is None or (only_in is not None and State(state) not in only_in):
                        pipe.reset()
                        return False
                    self._hook("note")
                    pipe.multi()
                    pipe.rpush(f"{key}:history", _history(state, state, actor, note))
                    pipe.execute()
                    return True
                except redis.WatchError:
                    continue
        raise Conflict(f"메모 경합이 {MAX_WATCH_RETRIES}회 반복됨 ({incident_id})")

    def actors(self, incident_id: str, to: State) -> set[str]:
        """그 상태로 바꾼 사람들 (예: 검증자). 승인자와 같은 사람인지 확인할 때 쓴다."""
        return {h["actor"] for h in (json.loads(x) for x in self.r.lrange(f"incident:{incident_id}:history", 0, -1))
                if h.get("to") == to.value}

    def transition(self, incident_id: str, target: State, actor: str, note: str = "",
                   result: dict | None = None) -> None:
        """상태를 바꾼다. 허용되지 않는 전이면 InvalidTransition. 동시에 바꾸려 하면 한쪽만 성공한다 (WATCH)."""
        key = f"incident:{incident_id}"
        result_json = json.dumps(result, ensure_ascii=False) if result is not None else None  # 직렬화 실패는 트랜잭션 전에
        with self.r.pipeline() as pipe:
            for _ in range(MAX_WATCH_RETRIES):
                try:
                    pipe.watch(key)
                    current = pipe.hget(key, "state")
                    if current is None:
                        raise KeyError(incident_id)
                    check(State(current), target)
                    self._hook("transition")
                    pipe.multi()
                    pipe.hset(key, "state", target.value)
                    if result_json is not None:
                        pipe.hset(key, "result", result_json)
                    pipe.rpush(f"{key}:history", _history(current, target.value, actor, note))
                    pipe.execute()
                    return
                except redis.WatchError:
                    continue
        raise Conflict(f"상태 전이 경합이 {MAX_WATCH_RETRIES}회 반복됨 ({incident_id})")

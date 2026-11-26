"""장애 저장소 (Redis). 접수·중복 제거·상태 전이·이력.

키
- incident:{id}          해시: state, payload(JSON), created_at, attempts, duplicates, result(JSON)
- incident:{id}:history  리스트: 상태 전이 이력 (시각, 이전, 다음, 주체, 메모)
- dedupe:{지문}          같은 장애의 첫 접수 id (TTL 동안)
- 스트림 incidents       처리할 장애 id (워커 소비자 그룹 workers)

중복 판단: 서비스 + 오류 종류 + 엔드포인트 + 메시지(숫자는 #으로 바꿈)의 지문이 같으면 같은 장애로 본다.
trace_id·시각처럼 알림마다 달라지는 값은 지문에 넣지 않는다. 같은 장애가 계속 와도 TTL 동안은 한 번만 처리한다.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime

import redis

from secure_fin_agent.orchestrator.states import State, check

STREAM = "incidents"
GROUP = "workers"
DEDUPE_TTL_S = 600


def _now() -> str:
    return datetime.now(UTC).isoformat()


def fingerprint(payload: dict) -> str:
    message = re.sub(r"\d+", "#", str(payload.get("message", "")))
    key = "|".join(str(payload.get(k, "")) for k in ("service", "error_type", "endpoint")) + "|" + message
    return hashlib.sha256(key.encode()).hexdigest()[:32]


class IncidentStore:
    def __init__(self, client: redis.Redis):
        self.r = client

    def ensure_group(self) -> None:
        try:
            self.r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except redis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    def create(self, payload: dict) -> tuple[str, bool]:
        """장애를 접수한다. (id, 새로 만들었는지). 같은 지문이 TTL 안에 있으면 기존 id를 돌려준다."""
        fp = fingerprint(payload)
        new_id = uuid.uuid4().hex[:12]
        # SET NX: 동시에 같은 장애가 두 번 들어와도 하나만 만든다
        if not self.r.set(f"dedupe:{fp}", new_id, nx=True, ex=DEDUPE_TTL_S):
            existing = self.r.get(f"dedupe:{fp}")
            if existing and self.r.exists(f"incident:{existing}"):
                self.r.hincrby(f"incident:{existing}", "duplicates", 1)
                return existing, False
            self.r.set(f"dedupe:{fp}", new_id, ex=DEDUPE_TTL_S)  # 지문은 남았는데 장애 기록이 없는 경우(만료 등)
        pipe = self.r.pipeline(transaction=True)
        pipe.hset(f"incident:{new_id}", mapping={"state": State.RECEIVED.value, "payload": json.dumps(payload),
                                                 "fingerprint": fp, "created_at": _now(), "attempts": 0,
                                                 "duplicates": 0})
        pipe.rpush(f"incident:{new_id}:history", json.dumps({"at": _now(), "from": None, "to": "received",
                                                             "actor": "intake", "note": ""}, ensure_ascii=False))
        pipe.xadd(STREAM, {"id": new_id})
        pipe.execute()
        return new_id, True

    def get(self, incident_id: str) -> dict | None:
        data = self.r.hgetall(f"incident:{incident_id}")
        if not data:
            return None
        history = [json.loads(h) for h in self.r.lrange(f"incident:{incident_id}:history", 0, -1)]
        return {"id": incident_id, "state": data["state"], "payload": json.loads(data["payload"]),
                "created_at": data["created_at"], "attempts": int(data["attempts"]),
                "duplicates": int(data["duplicates"]), "result": json.loads(data["result"]) if "result" in data else None,
                "history": history}

    def note(self, incident_id: str, actor: str, note: str) -> None:
        """상태는 그대로 두고 이력에만 남긴다 (예: 처리 실패 후 재시도 대기)."""
        state = self.r.hget(f"incident:{incident_id}", "state")
        self.r.rpush(f"incident:{incident_id}:history", json.dumps(
            {"at": _now(), "from": state, "to": state, "actor": actor, "note": note}, ensure_ascii=False))

    def transition(self, incident_id: str, target: State, actor: str, note: str = "",
                   result: dict | None = None) -> None:
        """상태를 바꾼다. 허용되지 않는 전이면 InvalidTransition. 동시에 바꾸려 하면 한쪽만 성공한다 (WATCH)."""
        key = f"incident:{incident_id}"
        with self.r.pipeline() as pipe:
            while True:
                try:
                    pipe.watch(key)
                    current = pipe.hget(key, "state")
                    if current is None:
                        raise KeyError(incident_id)
                    check(State(current), target)
                    pipe.multi()
                    pipe.hset(key, "state", target.value)
                    if result is not None:
                        pipe.hset(key, "result", json.dumps(result, ensure_ascii=False))
                    pipe.rpush(f"{key}:history", json.dumps({"at": _now(), "from": current, "to": target.value,
                                                             "actor": actor, "note": note}, ensure_ascii=False))
                    pipe.execute()
                    return
                except redis.WatchError:
                    continue

"""장애 접수 API (FastAPI). n8n이 알림을 정리해 POST /incidents 로 보낸다.

    uvicorn secure_fin_agent.orchestrator.app:app

인증: 모든 요청에 `Authorization: Bearer <API_TOKEN>` (서버의 .env.pipeline). 공용 서버라 127.0.0.1 포트도 다른 사용자가
접근할 수 있다 (Day 9 검토: 토큰 없이 아무나 검증·승인·반영까지 할 수 있었음). 호스트 포트도 열지 않는다 (n8n은 내부 네트워크로 부름).
actor는 아직 요청에 적힌 이름이다. 사람 신원 확인과 감사 로그는 Day 13. 그 전에도 검증자와 승인자는 같은 이름일 수 없다.
메신저 버튼(Day 12, POST /incidents/{id}/action)은 Mattermost가 콜백에 넣은 누른 사람의 사용자 id를 actor로 쓰고,
버튼마다 (장애, 상태)에 묶인 토큰을 확인한다 (action_token.py).
"""
from __future__ import annotations

import hmac
import json
import os
from typing import Annotated, Literal

import redis
from fastapi import Depends, FastAPI, Header, HTTPException, Path
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from secure_fin_agent.orchestrator import action_token
from secure_fin_agent.orchestrator.states import InvalidTransition, State, check
from secure_fin_agent.orchestrator.store import MAX_WATCH_RETRIES, Conflict, IncidentStore, _history

Short = Annotated[str, StringConstraints(min_length=1, max_length=200)]
IncidentId = Annotated[str, Path(pattern=r"^[0-9a-f]{12}$")]  # 임의 문자열이면 다른 키(…:history)를 읽어 500이 났다
MAX_DETAILS_BYTES = 8_000


class IncidentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service: Short
    error_type: Short
    endpoint: Short
    message: Annotated[str, StringConstraints(max_length=2000)] = ""
    severity: Literal["critical", "high", "medium", "low", "warning"] = "high"
    trace_id: Annotated[str, StringConstraints(max_length=64)] | None = None
    details: dict = Field(default_factory=dict)

    @field_validator("details")
    @classmethod
    def _small(cls, v: dict) -> dict:
        if len(json.dumps(v, ensure_ascii=False).encode()) > MAX_DETAILS_BYTES:
            raise ValueError(f"details는 {MAX_DETAILS_BYTES}바이트까지")
        return v


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor: Short
    note: Annotated[str, StringConstraints(max_length=1000)] = ""


class ButtonAction(BaseModel):
    """메신저 버튼 (Day 12). n8n이 Mattermost 콜백을 옮긴다.

    누른 사람은 Mattermost 사용자 id로 판정한다. 사용자 이름은 계정 설정에서 바꿀 수 있어서, 이름으로 비교하면
    검증 후 이름을 바꾸고 승인하는 것으로 '검증자 ≠ 승인자'를 우회할 수 있었다 (Day 12 검토). 이름은 이력 메모에 표시용으로만 남긴다.
    """
    model_config = ConfigDict(extra="forbid")
    action: Literal["verify", "approve", "reject"]
    actor_id: Annotated[str, StringConstraints(pattern=r"^[a-z0-9]{26}$")]
    actor_name: Short
    token: Annotated[str, StringConstraints(max_length=128)]


def create_app(client: redis.Redis | None = None, token: str | None = None,
               action_secret: str | None = None) -> FastAPI:
    client = client or redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    token = token if token is not None else os.environ.get("API_TOKEN", "")
    if len(token) < 32:
        raise RuntimeError("API_TOKEN이 없거나 짧음 (32자 이상, .env.pipeline). 인증 없이 띄우지 않는다")
    action_secret = action_secret if action_secret is not None else os.environ.get("ACTION_SECRET", "")
    store = IncidentStore(client)
    store.ensure_group()

    def auth(authorization: Annotated[str, Header()] = "") -> None:
        if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "인증 필요")

    # /docs·/openapi.json도 끈다 (공용 서버에서 API 구조를 공개하지 않음)
    app = FastAPI(title="secure-fin-agent orchestrator", docs_url=None, redoc_url=None, openapi_url=None,
                  dependencies=[Depends(auth)])

    def move(incident_id: str, target: State, decision: Decision) -> dict:
        try:
            store.transition(incident_id, target, decision.actor, decision.note)
        except KeyError:
            raise HTTPException(404, "장애 없음") from None
        except InvalidTransition as e:
            raise HTTPException(409, str(e)) from None
        except Conflict as e:
            raise HTTPException(503, str(e)) from None
        return store.get(incident_id)

    @app.get("/health")
    def health():
        return {"status": "ok", "redis": bool(client.ping())}

    @app.post("/incidents", status_code=201)
    def create(body: IncidentIn):
        try:
            incident_id, created = store.create(body.model_dump())
        except Conflict as e:
            raise HTTPException(503, str(e)) from None
        incident = store.get(incident_id)
        if not created:
            return JSONResponse(status_code=200, content={"id": incident_id, "state": incident["state"],
                                                          "duplicate": True, "duplicates": incident["duplicates"]})
        return {"id": incident_id, "state": incident["state"], "duplicate": False,
                "recurrence_of": incident["recurrence_of"]}

    @app.get("/incidents/{incident_id}")
    def get(incident_id: IncidentId):
        incident = store.get(incident_id)
        if incident is None:
            raise HTTPException(404, "장애 없음")
        return incident

    @app.post("/incidents/{incident_id}/verify")
    def verify(incident_id: IncidentId, decision: Decision):
        return move(incident_id, State.AWAITING_APPROVAL, decision)

    def approve_as(incident_id: str, decision: Decision, expected: State | None = None) -> dict:
        # 검증(시행세칙 제2조의7 제3호)과 승인(제7호)은 다른 사람이 한다
        if decision.actor in store.actors(incident_id, State.AWAITING_APPROVAL):
            raise HTTPException(403, "검증한 사람은 승인할 수 없음")
        if expected is not None:
            return move_from(incident_id, expected, State.APPROVED, decision)
        return move(incident_id, State.APPROVED, decision)

    def move_from(incident_id: str, expected: State, target: State, decision: Decision) -> dict:
        """지금 상태가 expected일 때만 전이한다 (버튼 토큰을 확인한 그 상태).

        store.transition은 '현재 상태에서 허용되는 전이인지'만 본다. 토큰 확인과 전이 사이에 다른 사람의 결정이 먼저 반영되면
        1단계 [반려] 토큰으로 승인 대기 장애를 반려할 수 있었다 (Day 12 검토, 테스트로 재현). store.py는 뮤테이션 결과에 고정돼 있어
        같은 WATCH 트랜잭션을 여기서 상태 비교와 함께 한다.
        """
        key = f"incident:{incident_id}"
        with client.pipeline() as pipe:
            for _ in range(MAX_WATCH_RETRIES):
                try:
                    pipe.watch(key)
                    current = pipe.hget(key, "state")
                    if current is None:
                        raise HTTPException(404, "장애 없음")
                    if current != expected.value:
                        raise HTTPException(409, f"그 사이 단계가 바뀜 ({expected.value} → {current})")
                    check(State(current), target)
                    store._hook("button")
                    pipe.multi()
                    pipe.hset(key, "state", target.value)
                    pipe.rpush(f"{key}:history", _history(current, target.value, decision.actor, decision.note))
                    pipe.execute()
                    return store.get(incident_id)
                except redis.WatchError:
                    continue
                except InvalidTransition as e:
                    raise HTTPException(409, str(e)) from None
        raise HTTPException(503, "상태 전이 경합 반복")

    @app.post("/incidents/{incident_id}/approve")
    def approve(incident_id: IncidentId, decision: Decision):
        return approve_as(incident_id, decision)

    @app.post("/incidents/{incident_id}/reject")
    def reject(incident_id: IncidentId, decision: Decision):
        return move(incident_id, State.REJECTED, decision)

    @app.post("/incidents/{incident_id}/deploy")
    def deploy(incident_id: IncidentId, decision: Decision):
        return move(incident_id, State.DEPLOYED, decision)

    @app.post("/incidents/{incident_id}/action")
    def button(incident_id: IncidentId, body: ButtonAction):
        """버튼 하나 = 지금 단계의 결정 하나. 토큰은 (장애, 지금 상태)에 묶여 있다 (action_token.py)."""
        if len(action_secret) < action_token.MIN_SECRET:
            raise HTTPException(503, "버튼 처리 꺼짐 (ACTION_SECRET 없음)")
        state = store.state(incident_id)
        if state is None:
            raise HTTPException(404, "장애 없음")
        if not action_token.verify(action_secret, incident_id, state.value, body.token):
            raise HTTPException(403, "버튼이 지금 단계의 것이 아님 (이미 처리됐거나 위조)")
        decision = Decision(actor=f"mattermost:{body.actor_id}", note=f"메신저 버튼 ({body.actor_name})")
        if body.action == "reject":
            incident = move_from(incident_id, state, State.REJECTED, decision)
        elif body.action == "verify" and state == State.AWAITING_VERIFICATION:
            incident = move_from(incident_id, state, State.AWAITING_APPROVAL, decision)
        elif body.action == "approve" and state == State.AWAITING_APPROVAL:
            incident = approve_as(incident_id, decision, expected=state)
        else:
            raise HTTPException(409, f"{state.value} 단계에서 {body.action} 불가")
        if incident["state"] == State.AWAITING_APPROVAL.value:  # 다음 단계(승인) 버튼용
            incident["next_token"] = action_token.sign(action_secret, incident_id, incident["state"])
        return incident

    return app


app = create_app() if os.environ.get("REDIS_URL") else None

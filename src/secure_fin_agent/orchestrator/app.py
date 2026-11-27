"""장애 접수 API (FastAPI). n8n이 알림을 정리해 POST /incidents 로 보낸다.

    uvicorn secure_fin_agent.orchestrator.app:app

인증: 모든 요청에 `Authorization: Bearer <API_TOKEN>` (서버의 .env.pipeline). 공용 서버라 127.0.0.1 포트도 다른 사용자가
접근할 수 있다 (Day 9 검토: 토큰 없이 아무나 검증·승인·반영까지 할 수 있었음). 호스트 포트도 열지 않는다 (n8n은 내부 네트워크로 부름).
actor는 아직 요청에 적힌 이름이다. 사람 신원 확인(메신저 사용자)과 감사 로그는 Day 13. 그 전에도 검증자와 승인자는 같은 이름일 수 없다.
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

from secure_fin_agent.orchestrator.states import InvalidTransition, State
from secure_fin_agent.orchestrator.store import Conflict, IncidentStore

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


def create_app(client: redis.Redis | None = None, token: str | None = None) -> FastAPI:
    client = client or redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    token = token if token is not None else os.environ.get("API_TOKEN", "")
    if len(token) < 32:
        raise RuntimeError("API_TOKEN이 없거나 짧음 (32자 이상, .env.pipeline). 인증 없이 띄우지 않는다")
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

    @app.post("/incidents/{incident_id}/approve")
    def approve(incident_id: IncidentId, decision: Decision):
        # 검증(시행세칙 제2조의7 제3호)과 승인(제7호)은 다른 사람이 한다
        if decision.actor in store.actors(incident_id, State.AWAITING_APPROVAL):
            raise HTTPException(403, "검증한 사람은 승인할 수 없음")
        return move(incident_id, State.APPROVED, decision)

    @app.post("/incidents/{incident_id}/reject")
    def reject(incident_id: IncidentId, decision: Decision):
        return move(incident_id, State.REJECTED, decision)

    @app.post("/incidents/{incident_id}/deploy")
    def deploy(incident_id: IncidentId, decision: Decision):
        return move(incident_id, State.DEPLOYED, decision)

    return app


app = create_app() if os.environ.get("REDIS_URL") else None

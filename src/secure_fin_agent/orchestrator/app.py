"""장애 접수 API (FastAPI). n8n이 알림을 정리해 POST /incidents 로 보낸다.

    uvicorn secure_fin_agent.orchestrator.app:app

인증은 아직 없다: 내부 네트워크에서만 접근 가능하게 둔다 (Day 9 네트워크 구조). 사람별 권한·감사 로그는 Day 13.
"""
from __future__ import annotations

import os
from typing import Annotated, Literal

import redis
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from secure_fin_agent.orchestrator.states import InvalidTransition, State
from secure_fin_agent.orchestrator.store import IncidentStore

Short = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class IncidentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service: Short
    error_type: Short
    endpoint: Short
    message: Annotated[str, StringConstraints(max_length=2000)] = ""
    severity: Literal["critical", "high", "medium", "low", "warning"] = "high"
    trace_id: Annotated[str, StringConstraints(max_length=64)] | None = None
    details: dict = Field(default_factory=dict)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor: Short
    note: Annotated[str, StringConstraints(max_length=1000)] = ""


def create_app(client: redis.Redis | None = None) -> FastAPI:
    client = client or redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    store = IncidentStore(client)
    store.ensure_group()
    app = FastAPI(title="secure-fin-agent orchestrator")

    def move(incident_id: str, target: State, decision: Decision) -> dict:
        try:
            store.transition(incident_id, target, decision.actor, decision.note)
        except KeyError:
            raise HTTPException(404, "장애 없음") from None
        except InvalidTransition as e:
            raise HTTPException(409, str(e)) from None
        return store.get(incident_id)

    @app.get("/health")
    def health():
        return {"status": "ok", "redis": bool(client.ping())}

    @app.post("/incidents", status_code=201)
    def create(body: IncidentIn):
        incident_id, created = store.create(body.model_dump())
        incident = store.get(incident_id)
        if not created:
            from fastapi.responses import JSONResponse

            return JSONResponse(status_code=200, content={"id": incident_id, "state": incident["state"],
                                                          "duplicate": True, "duplicates": incident["duplicates"]})
        return {"id": incident_id, "state": incident["state"], "duplicate": False}

    @app.get("/incidents/{incident_id}")
    def get(incident_id: str):
        incident = store.get(incident_id)
        if incident is None:
            raise HTTPException(404, "장애 없음")
        return incident

    @app.post("/incidents/{incident_id}/verify")
    def verify(incident_id: str, decision: Decision):
        return move(incident_id, State.AWAITING_APPROVAL, decision)

    @app.post("/incidents/{incident_id}/approve")
    def approve(incident_id: str, decision: Decision):
        return move(incident_id, State.APPROVED, decision)

    @app.post("/incidents/{incident_id}/reject")
    def reject(incident_id: str, decision: Decision):
        return move(incident_id, State.REJECTED, decision)

    @app.post("/incidents/{incident_id}/deploy")
    def deploy(incident_id: str, decision: Decision):
        return move(incident_id, State.DEPLOYED, decision)

    return app


app = create_app() if os.environ.get("REDIS_URL") else None

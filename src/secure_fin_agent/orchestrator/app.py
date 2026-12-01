"""장애 접수 API (FastAPI). n8n이 알림을 정리해 POST /incidents 로 보낸다.

    uvicorn secure_fin_agent.orchestrator.app:app

인증: 모든 요청에 `Authorization: Bearer <API_TOKEN>` (서버의 .env.pipeline). 공용 서버라 127.0.0.1 포트도 다른 사용자가
접근할 수 있다 (Day 9 검토: 토큰 없이 아무나 검증·승인·반영까지 할 수 있었음). 호스트 포트도 열지 않는다 (n8n은 내부 네트워크로 부름).

사람의 결정(검증·승인·반려)은 메신저 버튼(POST /incidents/{id}/action)으로만 받는다. Mattermost가 콜백에 넣은 누른 사람의
사용자 id를 actor로 쓰고, 버튼마다 (장애, 상태)에 묶인 토큰을 확인한다 (action_token.py, Day 12).
Day 13: 요청 본문의 actor를 그대로 쓰던 /verify·/approve·/reject를 없앴다. API 토큰 하나로 "kim"으로 검증하고 "lee"로 승인할 수
있었다 (검증자 ≠ 승인자 규칙이 이름 문자열 비교였음). 같은 우회가 막혔는지는 tests/test_guardrails.py가 확인한다.

반영(POST /incidents/{id}/deploy, 시행세칙 제6호 '담당자 이외의 자'): API 토큰과 다른 배포 토큰(X-Deploy-Token, DEPLOY_TOKEN)이
있어야 한다. n8n과 실행기(Agent)는 배포 토큰을 받지 않는다. 반영 직전에 감사 로그를 검증해서 깨져 있으면 거부한다.
감사 로그(audit.py): 이 API가 이력을 쓸 때마다 봉인하고 앵커(AUDIT_ANCHOR, 컨테이너 볼륨)를 남긴다.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
from pathlib import Path as FsPath
from typing import Annotated, Literal

import redis
from fastapi import Depends, FastAPI, Header, HTTPException, Path
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from secure_fin_agent.orchestrator import action_token
from secure_fin_agent.orchestrator.audit import AuditLog, receipts_key
from secure_fin_agent.orchestrator.states import InvalidTransition, State, check
from secure_fin_agent.orchestrator.store import MAX_WATCH_RETRIES, Conflict, IncidentStore, _history

log = logging.getLogger(__name__)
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
               action_secret: str | None = None, deploy_token: str | None = None,
               audit_secret: str | None = None, audit_anchor: str | None = None,
               button_roles: dict[str, set[str]] | None = None) -> FastAPI:
    client = client or redis.Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    token = token if token is not None else os.environ.get("API_TOKEN", "")
    if len(token) < 32:
        raise RuntimeError("API_TOKEN이 없거나 짧음 (32자 이상, .env.pipeline). 인증 없이 띄우지 않는다")
    action_secret = action_secret if action_secret is not None else os.environ.get("ACTION_SECRET", "")
    # Day 19: 버튼 결정 권한 (Mattermost 사용자 id). 검증은 검증자만, 승인은 승인자만, 거부는 둘 중 하나.
    # 설정이 없으면 버튼을 받지 않는다 (채널에 있는 누구나 승인하던 상태로 돌아가지 않게)
    if button_roles is None:
        button_roles = {role: {x for x in os.environ.get(var, "").split(",") if x.strip()}
                        for role, var in (("verify", "SFA_VERIFIERS"), ("approve", "SFA_APPROVERS"))}
    allowed = {"verify": set(button_roles.get("verify", ())), "approve": set(button_roles.get("approve", ()))}
    allowed["reject"] = allowed["verify"] | allowed["approve"]
    deploy_token = deploy_token if deploy_token is not None else os.environ.get("DEPLOY_TOKEN", "")
    if deploy_token and (len(deploy_token) < 32 or deploy_token == token):
        raise RuntimeError("DEPLOY_TOKEN은 32자 이상이고 API_TOKEN과 달라야 함 (배포는 별도 주체)")
    audit_secret = audit_secret if audit_secret is not None else os.environ.get("AUDIT_SECRET", "")
    audit_anchor = audit_anchor if audit_anchor is not None else os.environ.get("AUDIT_ANCHOR", "")
    audit = AuditLog(client, audit_secret, FsPath(audit_anchor) if audit_anchor else None) if audit_secret else None
    store = IncidentStore(client)
    store.ensure_group()

    def seal(incident_id: str) -> None:
        if audit is not None and not (v := audit.seal(incident_id)).ok:   # 봉인 거부는 변조 신호 → 로그로 남긴다 (반영은 full_check가 막음)
            log.warning("감사 봉인 거부 %s: %s", incident_id, v.reason)

    def auth(authorization: Annotated[str, Header()] = "") -> None:
        if not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "인증 필요")

    # /docs·/openapi.json도 끈다 (공용 서버에서 API 구조를 공개하지 않음)
    app = FastAPI(title="secure-fin-agent orchestrator", docs_url=None, redoc_url=None, openapi_url=None,
                  dependencies=[Depends(auth)])

    @app.get("/health")
    def health():
        return {"status": "ok", "redis": bool(client.ping())}

    @app.post("/incidents", status_code=201)
    def create(body: IncidentIn):
        try:
            incident_id, created = store.create(body.model_dump())
        except Conflict as e:
            raise HTTPException(503, str(e)) from None
        seal(incident_id)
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

    @app.get("/incidents/{incident_id}/audit")
    def audit_check(incident_id: IncidentId):
        if audit is None:
            raise HTTPException(503, "감사 로그 꺼짐 (AUDIT_SECRET 없음)")
        if store.state(incident_id) is None:
            raise HTTPException(404, "장애 없음")
        return audit.full_check(incident_id).as_dict()

    def approve_as(incident_id: str, decision: Decision, expected: State) -> dict:
        # 검증(시행세칙 제2조의7 제3호)과 승인(제7호)은 다른 사람이 한다
        if decision.actor in store.actors(incident_id, State.AWAITING_APPROVAL):
            raise HTTPException(403, "검증한 사람은 승인할 수 없음")
        return move_from(incident_id, expected, State.APPROVED, decision)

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
                    result_raw = pipe.hget(key, "result")      # 영수증에 묶을 결과 (WATCH 안에서 읽음)
                    if current is None:
                        raise HTTPException(404, "장애 없음")
                    if current != expected.value:
                        raise HTTPException(409, f"그 사이 단계가 바뀜 ({expected.value} → {current})")
                    check(State(current), target)
                    store._hook("button")
                    entry = _history(current, target.value, decision.actor, decision.note)
                    pipe.multi()
                    pipe.hset(key, "state", target.value)
                    pipe.rpush(f"{key}:history", entry)
                    if audit is not None:  # 결정 영수증: 같은 트랜잭션에서 (audit.receipt)
                        pipe.rpush(receipts_key(incident_id), audit.receipt(incident_id, entry, result_raw))
                    pipe.execute()
                    return store.get(incident_id)
                except redis.WatchError:
                    continue
                except InvalidTransition as e:
                    raise HTTPException(409, str(e)) from None
        raise HTTPException(503, "상태 전이 경합 반복")

    @app.post("/incidents/{incident_id}/deploy")
    def deploy(incident_id: IncidentId, decision: Decision,
               x_deploy_token: Annotated[str, Header()] = ""):
        """반영은 배포 주체만. 승인 상태(states.py)이고 감사 로그가 온전할 때만 (Agent·n8n은 배포 토큰이 없다)."""
        if not deploy_token or audit is None:
            raise HTTPException(503, "반영 꺼짐 (DEPLOY_TOKEN·AUDIT_SECRET 필요)")
        if not hmac.compare_digest(x_deploy_token.encode(), deploy_token.encode()):
            raise HTTPException(403, "배포 토큰 필요 (배포는 별도 주체)")
        if store.state(incident_id) is None:
            raise HTTPException(404, "장애 없음")
        # 봉인(seal)이 아니라 검증(verify)만: 반영 때 봉인하면 봉인 안 된 꼬리(누가 넣었는지 모르는 이력)를 정상으로 굳힌다 (Day 13 검토)
        verdict = audit.full_check(incident_id, for_deploy=True)   # 체인·봉인·영수증·앵커·검증자 ≠ 승인자 (audit.py)
        if not verdict.ok:
            raise HTTPException(409, f"감사 로그 검증 실패: {verdict.reason}")
        incident = move_from(incident_id, State.APPROVED, State.DEPLOYED,
                             Decision(actor=f"deploy:{decision.actor}", note=decision.note))
        seal(incident_id)
        return store.get(incident_id) or incident

    @app.post("/incidents/{incident_id}/action")
    def button(incident_id: IncidentId, body: ButtonAction):
        """버튼 하나 = 지금 단계의 결정 하나. 토큰은 (장애, 지금 상태)에 묶여 있다 (action_token.py)."""
        if len(action_secret) < action_token.MIN_SECRET:
            raise HTTPException(503, "버튼 처리 꺼짐 (ACTION_SECRET 없음)")
        if not (allowed["verify"] and allowed["approve"]):
            raise HTTPException(503, "버튼 처리 꺼짐 (검증자·승인자 설정 없음: SFA_VERIFIERS·SFA_APPROVERS)")
        state = store.state(incident_id)
        if state is None:
            raise HTTPException(404, "장애 없음")
        if not action_token.verify(action_secret, incident_id, state.value, body.token):
            raise HTTPException(403, "버튼이 지금 단계의 것이 아님 (이미 처리됐거나 위조)")
        if body.actor_id not in allowed[body.action]:
            raise HTTPException(403, f"{body.action} 권한 없음 (등록된 {'검증자' if body.action == 'verify' else '승인자' if body.action == 'approve' else '검증자·승인자'}만)")
        decision = Decision(actor=f"mattermost:{body.actor_id}", note=f"메신저 버튼 ({body.actor_name})")
        if body.action == "reject":
            incident = move_from(incident_id, state, State.REJECTED, decision)
        elif body.action == "verify" and state == State.AWAITING_VERIFICATION:
            incident = move_from(incident_id, state, State.AWAITING_APPROVAL, decision)
        elif body.action == "approve" and state == State.AWAITING_APPROVAL:
            incident = approve_as(incident_id, decision, expected=state)
        else:
            raise HTTPException(409, f"{state.value} 단계에서 {body.action} 불가")
        seal(incident_id)
        if incident["state"] == State.AWAITING_APPROVAL.value:  # 다음 단계(승인) 버튼용
            incident["next_token"] = action_token.sign(action_secret, incident_id, incident["state"])
        return incident

    return app


app = create_app() if os.environ.get("REDIS_URL") else None

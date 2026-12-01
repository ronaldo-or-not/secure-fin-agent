"""Day 12: 워커 ↔ Agent 연결, 결과 알림, 메신저 버튼 (fakeredis, 가짜 Agent)."""
import fakeredis
import pytest
from fastapi.testclient import TestClient

from secure_fin_agent.orchestrator import action_token
from secure_fin_agent.orchestrator.agent_processor import NoWorkspace, make_processor, symptom_of
from secure_fin_agent.orchestrator.app import create_app
from secure_fin_agent.orchestrator.mm_message import message
from secure_fin_agent.orchestrator.notifier import notify, pending_notifications
from secure_fin_agent.orchestrator.states import State
from secure_fin_agent.orchestrator.store import IncidentStore
from secure_fin_agent.orchestrator.worker import Worker

ALERT = {"service": "fin-service", "error_type": "PrivacyLeak", "endpoint": "POST /notifications",
         "message": "알림 메시지에 14자리 계좌번호 노출 (3건)", "severity": "critical", "trace_id": "t-1",
         "details": {"scenario": "pilot", "team": "결제플랫폼팀", "deploy_version": "v1.4.2"}}
TOKEN, SECRET = "t" * 40, "s" * 40
KIM = {"actor_id": "k" * 26, "actor_name": "kim"}      # Mattermost 사용자 id + 표시 이름
LEE = {"actor_id": "l" * 26, "actor_name": "lee"}
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def agent_result(status, stop_reason=None):
    return {"status": status, "stop_reason": stop_reason, "root_cause": {"file": "fin_service/logging_utils.py",
            "function": "ACCOUNT_DIGITS"}, "explanation": "14자리 누락", "diff": "--- a\n+++ b\n" if status != "failed" else None,
            "repro_valid": status == "fixed_candidate", "attempts": 1, "test_result": {"status": "passed"},
            "steps": [{"node": "gather", "code_hits": ["c1"], "knowledge_hits": ["k1"]}], "totals": {"llm_calls": 3}}


class FakeAgent:
    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def __call__(self, symptom, ws, max_attempts, expected_error=None):
        self.calls.append(symptom)
        r = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def store():
    return IncidentStore(fakeredis.FakeRedis(decode_responses=True))


def worker(store, agent, prepare=lambda inc, tmp: tmp):
    return Worker(store, "w1", make_processor(store, "w1", prepare, agent))


def test_candidate_goes_to_verification_with_weak_evidence_flag(store):
    agent = FakeAgent(agent_result("unverified_candidate"))
    incident_id, _ = store.create(ALERT)
    assert worker(store, agent).run_once(block_ms=10) == incident_id
    inc = store.get(incident_id)
    assert inc["state"] == State.AWAITING_VERIFICATION and inc["result"]["weak_evidence"] is True
    assert inc["result"]["evidence"] == {"code": ["c1"], "knowledge": ["k1"]}
    assert "결제플랫폼팀" in agent.calls[0] and "v1.4.2" in agent.calls[0]


def test_agent_failure_is_not_retried_by_the_worker(store):
    # 재시도 중첩: Agent가 수정 3회를 다 쓰고 실패한 것을 워커가 다시 돌리면 장애 하나에 수정안이 9번 만들어진다
    agent = FakeAgent(agent_result("failed", "재시도 상한(3회) 소진"))
    incident_id, _ = store.create(ALERT)
    w = worker(store, agent)
    w.run_once(block_ms=10)
    assert store.state(incident_id) == State.FAILED and len(agent.calls) == 1
    assert w.run_once(block_ms=10) is None                                   # 확인(ACK)됨: 다시 가져가지 않음
    assert store.r.xpending("incidents", "workers")["pending"] == 0


def test_tool_error_is_retried_by_the_worker_up_to_its_limit(store):
    agent = FakeAgent(agent_result("failed", "도구 오류: ConnectionError: 끊김"))
    incident_id, _ = store.create(ALERT)
    w = Worker(store, "w1", make_processor(store, "w1", lambda inc, tmp: tmp, agent), claim_idle_ms=0)
    for _ in range(5):
        w.run_once(block_ms=10)
    assert store.state(incident_id) == State.FAILED and len(agent.calls) == 3   # 워커 시도 상한 3


def test_missing_workspace_fails_immediately(store):
    def no_ws(inc, tmp):
        raise NoWorkspace("모름")

    agent = FakeAgent(agent_result("fixed_candidate"))
    incident_id, _ = store.create(ALERT)
    worker(store, agent, no_ws).run_once(block_ms=10)
    assert store.state(incident_id) == State.FAILED and agent.calls == []


def test_hundred_alerts_reach_the_agent_once(store):
    # 완료 기준(접수 API 계층): trace_id·숫자만 다른 같은 알림 100번 → 장애 1건 → Agent 1번
    agent = FakeAgent(agent_result("fixed_candidate"))
    ids = {store.create({**ALERT, "trace_id": f"t-{i}", "message": f"알림 메시지에 14자리 계좌번호 노출 ({i}건)"})[0]
           for i in range(100)}
    w = worker(store, agent)
    while w.run_once(block_ms=10):
        pass
    assert len(ids) == 1 and len(agent.calls) == 1 and store.get(ids.pop())["duplicates"] == 99


def test_notify_once_per_state_and_resend_after_failure(store):
    incident_id, _ = store.create(ALERT)
    worker(store, FakeAgent(agent_result("fixed_candidate"))).run_once(block_ms=10)
    sent = []

    def broken(body):
        raise OSError("n8n 꺼짐")

    assert notify(store, incident_id, broken, SECRET) is False
    assert pending_notifications(store) == [incident_id]
    assert notify(store, incident_id, sent.append, SECRET) is True
    assert notify(store, incident_id, sent.append, SECRET) is False and len(sent) == 1
    assert pending_notifications(store) == []
    assert action_token.verify(SECRET, incident_id, "awaiting_verification", sent[0]["token"],
                               store.r.hget(f"incident:{incident_id}", "result"))      # 토큰은 결과 원문에 묶임 (Day 19)
    assert not action_token.verify(SECRET, incident_id, "awaiting_verification", sent[0]["token"])
    assert sent[0]["result"]["agent_status"] == "fixed_candidate"


def test_notify_is_retried_when_the_runner_dies_before_marking(store):
    # 검토 지적: 표시를 먼저 남기고 보내면, 그 사이 실행기가 죽었을 때 표시만 남아 다시 보내지 않았다
    incident_id, _ = store.create(ALERT)
    worker(store, FakeAgent(agent_result("fixed_candidate"))).run_once(block_ms=10)

    def dies(body):
        raise KeyboardInterrupt  # 보내는 도중 프로세스가 끝남

    with pytest.raises(KeyboardInterrupt):
        notify(store, incident_id, dies, SECRET)
    assert pending_notifications(store) == [incident_id]


def test_failed_without_result_shows_the_reason(store):
    incident_id, _ = store.create(ALERT)
    agent = FakeAgent(agent_result("failed", "도구 오류: ConnectionError: 끊김"))
    w = Worker(store, "w1", make_processor(store, "w1", lambda inc, tmp: tmp, agent), claim_idle_ms=0)
    for _ in range(5):
        w.run_once(block_ms=10)
    assert message(store.get(incident_id), SECRET)["result"]["stop_reason"] == "시도 3회 초과"

    def no_ws(inc, tmp):
        raise NoWorkspace("모름")

    other, _ = store.create({**ALERT, "message": "다른 장애"})
    worker(store, agent, no_ws).run_once(block_ms=10)
    assert "작업 공간 없음" in message(store.get(other), SECRET)["result"]["stop_reason"]


def test_failed_incident_message_has_no_buttons(store):
    incident_id, _ = store.create(ALERT)
    worker(store, FakeAgent(agent_result("failed", "상한"))).run_once(block_ms=10)
    assert "token" not in message(store.get(incident_id), SECRET)



class _MMResponse:
    """Mattermost 콜백 응답을 예전 /action 응답처럼 읽는다 (상태 코드 = sfa_status)."""

    def __init__(self, resp):
        self.raw = resp
        self._b = resp.json() if resp.status_code == 200 else {"sfa_status": resp.status_code}
        self.status_code = self._b.get("sfa_status", resp.status_code)

    def json(self):
        out = {"state": self._b.get("sfa_state"), "detail": self._b.get("sfa_detail"), "update": self._b.get("update"),
               "ephemeral_text": self._b.get("ephemeral_text")}
        if self._b.get("sfa_next_token"):
            out["next_token"] = self._b["sfa_next_token"]
        return out


def mm_post(api, url, json, headers=None):
    """Day 19: 버튼은 Mattermost가 접수 API로 직접 보낸다 (API 토큰 없음, Mattermost 콜백 형식)."""
    iid = url.split("/")[2]
    body = {"user_id": json["actor_id"], "user_name": json["actor_name"], "post_id": "p" * 26,
            "channel_id": "c" * 26, "context": {"id": iid, "action": json["action"], "token": json["token"]}}
    return _MMResponse(api.post(url.replace("/action", "/mattermost"), json=body))

def _api(store, secret=SECRET):
    return TestClient(create_app(store.r, TOKEN, secret, callback_hosts={"testclient"}, button_roles={"verify": {"k" * 26, "l" * 26}, "approve": {"k" * 26, "l" * 26}}))


def _at_verification(store):
    incident_id, _ = store.create(ALERT)
    worker(store, FakeAgent(agent_result("fixed_candidate"))).run_once(block_ms=10)
    return incident_id, action_token.sign(SECRET, incident_id, "awaiting_verification", store.r.hget(f"incident:{incident_id}", "result"))


def test_buttons_walk_two_stages_with_different_people(store):
    api = _api(store)
    incident_id, tok = _at_verification(store)
    url = f"/incidents/{incident_id}/action"
    r = mm_post(api, url, json={"action": "verify", **KIM, "token": tok}, headers=AUTH)
    assert r.status_code == 200 and r.json()["state"] == "awaiting_approval"
    next_tok = r.json()["next_token"]
    # 같은 버튼을 다시 누름 / 검증 단계 토큰으로 승인 → 상태가 바뀌어 토큰이 맞지 않는다
    assert mm_post(api, url, json={"action": "verify", **KIM, "token": tok}, headers=AUTH).status_code == 403
    assert mm_post(api, url, json={"action": "approve", **LEE, "token": tok}, headers=AUTH).status_code == 403
    assert mm_post(api, url, json={"action": "approve", **KIM, "token": next_tok}, headers=AUTH).status_code == 403
    r = mm_post(api, url, json={"action": "approve", **LEE, "token": next_tok}, headers=AUTH)
    assert r.status_code == 200 and r.json()["state"] == "approved" and "next_token" not in r.json()
    assert [(h["actor"], h["note"]) for h in store.get(incident_id)["history"] if h["to"] in ("awaiting_approval", "approved")] == [
        ("mattermost:" + "k" * 26, "메신저 버튼 (kim)"), ("mattermost:" + "l" * 26, "메신저 버튼 (lee)")]


def test_renaming_the_account_does_not_bypass_separation_of_duties(store):
    # 검토 지적: 이름으로 비교하면 검증 후 Mattermost 이름을 바꾸고 승인할 수 있었다 → 사용자 id로 비교
    api = _api(store)
    incident_id, tok = _at_verification(store)
    url = f"/incidents/{incident_id}/action"
    next_tok = mm_post(api, url, json={"action": "verify", **KIM, "token": tok}, headers=AUTH).json()["next_token"]
    renamed = {**KIM, "actor_name": "kim-renamed"}
    assert mm_post(api, url, json={"action": "approve", **renamed, "token": next_tok}, headers=AUTH).status_code == 403
    assert store.state(incident_id) == State.AWAITING_APPROVAL


def test_button_rejects_forged_or_wrong_stage_tokens(store):
    api = _api(store)
    incident_id, tok = _at_verification(store)
    url = f"/incidents/{incident_id}/action"
    assert mm_post(api, url, json={"action": "verify", **KIM, "token": "0" * 64}, headers=AUTH).status_code == 403
    other = action_token.sign("x" * 40, incident_id, "awaiting_verification", store.r.hget(f"incident:{incident_id}", "result"))
    assert mm_post(api, url, json={"action": "verify", **KIM, "token": other}, headers=AUTH).status_code == 403
    assert mm_post(api, url, json={"action": "approve", **KIM, "token": tok}, headers=AUTH).status_code == 409
    # Day 19: n8n이 API 토큰으로 부르던 /action은 없앴다 (n8n이 장악되면 누른 사람 id를 위조할 수 있었음)
    assert api.post(f"/incidents/{incident_id}/action", json={"action": "verify", **KIM, "token": tok},
                    headers=AUTH).status_code in (404, 405)
    r = mm_post(api, url, json={"action": "reject", **KIM, "token": tok}, headers=AUTH)
    assert r.status_code == 200 and r.json()["state"] == "rejected"
    assert store.state(incident_id) == State.REJECTED


def test_buttons_are_off_without_secret(store):
    incident_id, tok = _at_verification(store)
    r = mm_post(_api(store, secret=""), f"/incidents/{incident_id}/action",
                json={"action": "verify", **KIM, "token": tok}, headers=AUTH)
    assert r.status_code == 503
    with pytest.raises(ValueError):
        action_token.sign("short", incident_id, "awaiting_verification")


def test_symptom_includes_enrichment():
    s = symptom_of({"payload": ALERT, "duplicates": 4})
    assert ALERT["message"] in s and "결제플랫폼팀" in s and "4회" in s


def test_stale_stage_token_cannot_reject_after_the_stage_moved(store, monkeypatch):
    # 검토 지적: 토큰 확인과 전이 사이에 다른 사람의 [검증 완료]가 먼저 반영되면, 1단계 [반려] 토큰으로 승인 대기 장애가 반려됐다
    api = _api(store)
    incident_id, tok = _at_verification(store)
    fired = []

    def concurrent_verify(self, where):   # API 안의 저장소 객체에도 걸리도록 클래스에 건다
        if not fired:
            fired.append(where)
            store.transition(incident_id, State.AWAITING_APPROVAL, "kim", "동시에 누른 검증")

    monkeypatch.setattr(IncidentStore, "_hook", concurrent_verify)
    r = mm_post(api, f"/incidents/{incident_id}/action", json={"action": "reject", **LEE, "token": tok}, headers=AUTH)
    monkeypatch.undo()
    assert fired and r.status_code == 409 and store.state(incident_id) == State.AWAITING_APPROVAL


# ── Day 19: 버튼 결정 권한 (역할) ─────────────────────────────

def test_buttons_require_the_role_for_each_decision(store):
    # 검증자는 승인 불가, 승인자는 검증 불가, 역할 없는 채널 사용자는 아무 결정도 못 함 (토큰은 유효)
    park = {"actor_id": "p" * 26, "actor_name": "park"}
    api = TestClient(create_app(store.r, TOKEN, SECRET, callback_hosts={"testclient"}, button_roles={"verify": {KIM["actor_id"]}, "approve": {LEE["actor_id"]}}))
    incident_id, tok = _at_verification(store)
    url = f"/incidents/{incident_id}/action"
    for who, action in ((LEE, "verify"), (park, "verify"), (park, "reject")):
        r = mm_post(api, url, json={"action": action, **who, "token": tok}, headers=AUTH)
        assert r.status_code == 403 and "권한 없음" in r.json()["detail"], (who, action)
    next_tok = mm_post(api, url, json={"action": "verify", **KIM, "token": tok}, headers=AUTH).json()["next_token"]
    r = mm_post(api, url, json={"action": "approve", **KIM, "token": next_tok}, headers=AUTH)
    assert r.status_code == 403 and "권한 없음" in r.json()["detail"]
    assert mm_post(api, url, json={"action": "approve", **LEE, "token": next_tok}, headers=AUTH).json()["state"] == "approved"


def test_buttons_are_off_without_roles(store, monkeypatch):
    monkeypatch.delenv("SFA_VERIFIERS", raising=False)
    monkeypatch.delenv("SFA_APPROVERS", raising=False)
    api = TestClient(create_app(store.r, TOKEN, SECRET, callback_hosts={"testclient"}))
    incident_id, tok = _at_verification(store)
    r = mm_post(api, f"/incidents/{incident_id}/action", json={"action": "verify", **KIM, "token": tok}, headers=AUTH)
    assert r.status_code == 503 and store.state(incident_id).value == "awaiting_verification"
    monkeypatch.setenv("SFA_VERIFIERS", KIM["actor_id"])
    monkeypatch.setenv("SFA_APPROVERS", LEE["actor_id"])
    api = TestClient(create_app(store.r, TOKEN, SECRET, callback_hosts={"testclient"}))      # 환경 변수에서 읽는다 (운영 경로)
    r = mm_post(api, f"/incidents/{incident_id}/action", json={"action": "verify", **KIM, "token": tok}, headers=AUTH)
    assert r.json()["state"] == "awaiting_approval"

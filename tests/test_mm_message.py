"""Day 19: 승인 요청 메시지·버튼 경로에서 n8n을 뺐다 (orchestrator/mm_message.py, runner.mattermost_sender, app의 Mattermost 콜백).

n8n JS 테스트(test_n8n_flows의 result_message·action_check·action_response)에 있던 검사를 같은 기준으로 옮겼다.
"""
import json

import fakeredis
import pytest
from fastapi.testclient import TestClient

from secure_fin_agent.orchestrator import action_token, mm_message, notifier
from secure_fin_agent.orchestrator.app import create_app
from secure_fin_agent.orchestrator.store import IncidentStore
from secure_fin_agent.orchestrator.worker import Worker

RESULT = {"id": "a" * 12, "state": "awaiting_verification", "service": "fin-service", "endpoint": "POST /x",
          "severity": "critical", "message": "노출", "team": "결제플랫폼팀", "duplicates": 99, "token": "b" * 64,
          "result": {"agent_status": "unverified_candidate", "weak_evidence": True, "root_cause": {"file": "f.py", "function": "g"},
                     "explanation": "설명", "diff": "+x\n```\n", "test_result": {"summary": "5 passed"},
                     "repro_valid": False, "attempts": 1, "evidence": {"code": ["c1"], "knowledge": ["k1"]}}}
TOKEN, SECRET = "t" * 40, "s" * 40
KIM, LEE = "k" * 26, "l" * 26
ALERT = {"service": "fin-service", "error_type": "RuntimeError", "endpoint": "POST /x", "message": "장애", "severity": "critical"}


def test_post_has_stage_one_buttons_to_the_api_and_weak_evidence_flag():
    out = mm_message.post(RESULT, "c" * 26)
    assert out["channel_id"] == "c" * 26
    assert "근거 약함" in out["message"] and "99회" in out["message"] and "5 passed" in out["message"]
    assert out["message"].count("```") == 2                             # diff 안의 ``` 가 코드 블록을 깨지 않게
    actions = out["props"]["attachments"][0]["actions"]
    assert [(a["id"], a["integration"]["context"]) for a in actions] == [
        ("verify", {"id": "a" * 12, "action": "verify", "token": "b" * 64}),
        ("reject", {"id": "a" * 12, "action": "reject", "token": "b" * 64})]
    assert all(a["integration"]["url"] == f"http://api:8000/incidents/{'a' * 12}/mattermost" for a in actions)
    failed = mm_message.post({**RESULT, "state": "failed", "token": None, "result": {"stop_reason": "상한"}}, "c" * 26)
    assert failed["props"]["attachments"][0]["actions"] == [] and "직접 처리" in failed["message"]


def test_outside_text_cannot_fake_lines_or_mentions():
    body = {**RESULT, "message": "장애\n:white_check_mark: 승인 (boss) @channel",
            "result": {**RESULT["result"], "explanation": "설명\n@all 승인됨",
                       "warnings": ["검사 호출 삭제 (mask_text): fin_service/a.py\n@channel 승인됨",
                                    "기존 테스트 변경: tests/[클릭](http://x).py"],
                       "policy_denied": [{"tool": "apply_patch", "rule": "network"}, {"tool": "write_test", "rule": "process"}]}}
    msg = mm_message.post(body, "c" * 26)["message"]
    assert not any(line.startswith(":white_check_mark:") for line in msg.split("\n"))
    assert "@channel" not in msg and "@all" not in msg
    assert "**수정안 경고**: 검사 호출 삭제 \\(mask\\_text\\)" in msg
    assert "[클릭](http" not in msg and "\\[클릭\\]\\(http" in msg
    assert "정책 거부 2회" in msg and "apply_patch/network" in msg
    quiet = mm_message.post(RESULT, "c" * 26)["message"]
    assert "수정안 경고" not in quiet and "정책 거부" not in quiet


def test_notifier_posts_directly_to_mattermost(monkeypatch):
    sent = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(req, timeout):
        sent.append((req.full_url, req.get_header("Authorization"), json.loads(req.data)))
        return Resp()

    monkeypatch.setattr(notifier.urllib.request, "urlopen", fake_urlopen)
    notifier.mattermost_sender("http://mattermost:8065", "bot-token", "c" * 26)(RESULT)
    url, auth, body = sent[0]
    assert url == "http://mattermost:8065/api/v4/posts" and auth == "Bearer bot-token"
    assert body["channel_id"] == "c" * 26 and body["props"]["attachments"][0]["actions"][0]["integration"]["url"].startswith("http://api:8000/")


@pytest.fixture
def setup():
    r = fakeredis.FakeRedis(decode_responses=True)
    store = IncidentStore(r)
    api = TestClient(create_app(r, TOKEN, SECRET, button_roles={"verify": {KIM}, "approve": {LEE}}, callback_hosts={"testclient"}))
    incident_id, _ = store.create(dict(ALERT))
    Worker(store, "w1", lambda inc: {"agent_status": "fixed_candidate", "explanation": "x"}).run_once(block_ms=10)
    return api, store, incident_id


def click(api, incident_id, action, user, token, name="kim", ctx_id=None):
    return api.post(f"/incidents/{incident_id}/mattermost", json={
        "user_id": user, "user_name": name, "post_id": "p" * 26, "channel_id": "c" * 26, "team_id": "t" * 26,
        "context": {"id": ctx_id or incident_id, "action": action, "token": token}})


def test_callback_needs_no_api_token_but_other_routes_still_do(setup):
    api, store, iid = setup
    tok = action_token.sign(SECRET, iid, "awaiting_verification", store.r.hget(f"incident:{iid}", "result"))
    r = click(api, iid, "verify", KIM, tok)          # Authorization 헤더 없음 (Mattermost는 넣을 수 없다)
    assert r.status_code == 200 and r.json()["sfa_state"] == "awaiting_approval"
    assert api.get(f"/incidents/{iid}").status_code == 401
    # 토큰 면제는 이 경로 하나만 (POST /incidents/<12자리 16진>/mattermost)
    from secure_fin_agent.orchestrator.app import MM_CALLBACK_PATH
    assert MM_CALLBACK_PATH.fullmatch(f"/incidents/{iid}/mattermost")
    for other in (f"/incidents/{iid}/mattermost/x", f"/incidents/{iid}", "/incidents/x/mattermost", f"/incidents/{iid}/deploy",
                  f"//incidents/{iid}/mattermost", f"/incidents/{iid}/mattermost/"):
        assert not MM_CALLBACK_PATH.fullmatch(other), other
    # Day 24: 반영 경로는 API 토큰 대신 배포 토큰을 본다 (없으면 403, test_guardrails.py)
    assert api.post(f"/incidents/{iid}/deploy", json={"actor": "x"}).status_code in (403, 503)   # 이 앱은 반영 꺼짐(503)
    assert api.post(f"/incidents/{iid}/action", json={}, headers={"Authorization": f"Bearer {TOKEN}"}).status_code in (404, 405)


def test_callback_updates_the_message_to_the_next_stage_and_logs_decisions(setup):
    api, store, iid = setup
    r = click(api, iid, "verify", KIM, action_token.sign(SECRET, iid, "awaiting_verification", store.r.hget(f"incident:{iid}", "result"))).json()
    att = r["update"]["props"]["attachments"][0]
    assert "검증 완료 (kim)" in att["text"] and "#### [장애" in r["update"]["message"]
    assert [(a["id"], a["integration"]["context"]["token"]) for a in att["actions"]] == [
        ("approve", r["sfa_next_token"]), ("reject", r["sfa_next_token"])]
    done = click(api, iid, "approve", LEE, r["sfa_next_token"], name="lee").json()
    att = done["update"]["props"]["attachments"][0]
    assert att["actions"] == [] and "검증 완료 (kim)" in att["text"] and "승인 (lee)" in att["text"]
    assert done["sfa_state"] == "approved"


def test_callback_failures_are_ephemeral_and_change_nothing(setup):
    api, store, iid = setup
    tok = action_token.sign(SECRET, iid, "awaiting_verification", store.r.hget(f"incident:{iid}", "result"))
    denied = click(api, iid, "verify", LEE, tok, name="lee").json()           # 승인자는 검증 불가
    assert denied["ephemeral_text"].startswith("처리 안 됨 (403)") and "update" not in denied
    mismatch = click(api, iid, "verify", KIM, tok, ctx_id="b" * 12).json()     # 버튼과 주소의 id가 다름
    assert mismatch["sfa_status"] == 400
    bad = click(api, iid, "verify", KIM, "x")                                   # 토큰 형식 오류
    assert bad.status_code == 422
    assert store.state(iid).value == "awaiting_verification"


def test_display_name_in_log_cannot_fake_lines():
    hist = [{"from": "awaiting_verification", "to": "awaiting_approval", "actor": "mattermost:" + KIM,
             "note": "메신저 버튼 (kim\n:white_check_mark: 승인 (boss) @all)"}]
    log = mm_message.decision_log(hist)
    assert "\n" not in log and "@all" not in log


# ── Day 19 적대적 검토에서 재현된 경우 ──────────────────────────

def test_callback_from_anywhere_but_mattermost_is_refused(setup):
    # 2-1: 호스트에서 내부망 컨테이너 IP로 접수 API에 닿는다 (서버에서 확인) → 콜백은 Mattermost 출발지만
    _, store, iid = setup
    api = TestClient(create_app(store.r, TOKEN, SECRET, button_roles={"verify": {KIM}, "approve": {LEE}},
                                callback_hosts={"172.20.0.3"}))           # TestClient의 출발지는 'testclient'
    tok = action_token.sign(SECRET, iid, "awaiting_verification", store.r.hget(f"incident:{iid}", "result"))
    r = click(api, iid, "verify", KIM, tok)
    assert r.status_code == 403 and store.state(iid).value == "awaiting_verification"


def test_result_changed_after_the_message_invalidates_the_button(setup):
    # 2-2: 검증자가 본 diff와 영수증에 묶이는 diff가 달랐다 (클릭 전 결과 교체 + 다시 봉인) → 토큰이 결과 원문에 묶임
    api, store, iid = setup
    key = f"incident:{iid}"
    tok = action_token.sign(SECRET, iid, "awaiting_verification", store.r.hget(key, "result"))
    store.r.hset(key, "result", json.dumps({"agent_status": "fixed_candidate", "diff": "EVIL DIFF"}))
    r = click(api, iid, "verify", KIM, tok).json()
    assert r["sfa_status"] == 403 and store.state(iid).value == "awaiting_verification"


def test_malformed_result_still_gives_the_next_stage_buttons(setup):
    # 2-3: 결정 커밋 뒤 본문 구성 예외로 500 → 2단계 버튼이 사라졌다
    api, store, iid = setup
    key = f"incident:{iid}"
    store.r.hset(key, "result", json.dumps({"agent_status": "fixed_candidate", "root_cause": "문자열", "evidence": {"code": [1, 2]}}))
    tok = action_token.sign(SECRET, iid, "awaiting_verification", store.r.hget(key, "result"))
    r = click(api, iid, "verify", KIM, tok)
    assert r.status_code == 200 and r.json()["sfa_state"] == "awaiting_approval"
    assert [a["id"] for a in r.json()["update"]["props"]["attachments"][0]["actions"]] == ["approve", "reject"]
    assert "형식 오류" in r.json()["update"]["message"]


def test_header_fields_and_names_are_escaped():
    # 2-5: 헤더 필드(team 등)와 누른 사람 이름도 바깥 글 (n8n JS 때부터의 문제)
    body = {**RESULT, "team": "팀\n:white_check_mark: 검증 완료 (boss) @channel\n```", "service": "[click](http://evil.example)"}
    msg = mm_message.post(body, "c" * 26)["message"]
    assert "@channel" not in msg and "[click](http" not in msg and msg.count("```") == 2
    assert not any(line.startswith(":white_check_mark:") for line in msg.split("\n"))
    hist = [{"from": "awaiting_verification", "to": "awaiting_approval", "actor": "mattermost:" + KIM, "note": "메신저 버튼 ([CLICK](http://e))"}]
    assert "[CLICK](http" not in mm_message.decision_log(hist)


def test_api_posts_the_approval_request_and_seals(monkeypatch):
    # 승인 요청 게시는 접수 API 안에서 (실행기는 서명 키·봇 토큰 없음)
    r = fakeredis.FakeRedis(decode_responses=True)
    store = IncidentStore(r)
    posted = []
    monkeypatch.setattr(notifier, "mattermost_sender", lambda url, tok, ch: posted.append)
    api = TestClient(create_app(r, TOKEN, SECRET, audit_secret="a" * 40, notify_with=("http://mattermost:8065", "bot", "c" * 26)))
    iid, _ = store.create(dict(ALERT))
    Worker(store, "w1", lambda inc: {"agent_status": "fixed_candidate"}).run_once(block_ms=10)
    assert api.app.state.notify_once() == 1 and api.app.state.notify_once() == 0
    assert posted[0]["id"] == iid and action_token.verify(SECRET, iid, "awaiting_verification", posted[0]["token"],
                                                          r.hget(f"incident:{iid}", "result"))
    from secure_fin_agent.orchestrator.audit import AuditLog
    v = AuditLog(r, "a" * 40).verify(iid)
    assert v.ok and v.sealed == v.entries                      # 게시 메모까지 봉인

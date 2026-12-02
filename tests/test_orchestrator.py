"""Day 9: 장애 접수 API·큐·상태 전이 테스트 (fakeredis). 완료 기준:
같은 장애를 두 번 접수해도 한 번 처리되고, 워커를 죽였다 살려도 장애가 사라지지 않는다.
"""
import os
import time

import fakeredis
import pytest
import redis
from fastapi.testclient import TestClient

from secure_fin_agent.orchestrator.app import create_app
from secure_fin_agent.orchestrator.states import TRANSITIONS, InvalidTransition, State
from secure_fin_agent.orchestrator.store import IncidentStore, fingerprint
from secure_fin_agent.orchestrator.worker import Worker

ALERT = {"service": "fin-service", "error_type": "RuntimeError", "endpoint": "POST /transfers/overseas",
         "message": "환율 DB 타임아웃 (12초)", "severity": "critical", "trace_id": "abc123"}


TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(params=["fake", "real"])
def r(request):
    """fakeredis와, 있으면 실제 Redis(SFA_TEST_REDIS_URL, 전용 DB 번호)에서 같은 테스트를 돌린다.

    fakeredis는 단일 프로세스라 WATCH·XAUTOCLAIM 동작이 실제와 다를 수 있다 (Day 9 검토 지적). 서버에서 실제 Redis로도 돌린다.
    """
    if request.param == "fake":
        yield fakeredis.FakeRedis(decode_responses=True)
        return
    url = os.environ.get("SFA_TEST_REDIS_URL")
    if not url:
        pytest.skip("실제 Redis 없음 (SFA_TEST_REDIS_URL)")
    client = redis.Redis.from_url(url, decode_responses=True)
    assert client.connection_pool.connection_kwargs.get("db", 0) != 0, "테스트는 db 0(운영)을 쓰지 않는다"
    client.flushdb()
    yield client
    client.flushdb()


@pytest.fixture
def client(r):
    return TestClient(create_app(r, token=TOKEN), headers=AUTH)


# ── 중복 제거 ─────────────────────────────────────────────────

def test_same_incident_twice_is_processed_once(client, r):
    first = client.post("/incidents", json=ALERT)
    second = client.post("/incidents", json={**ALERT, "trace_id": "zzz999", "message": "환율 DB 타임아웃 (15초)"})
    assert first.status_code == 201 and second.status_code == 200
    assert second.json()["duplicate"] and second.json()["id"] == first.json()["id"]
    assert r.xlen("incidents") == 1  # 큐에는 한 번만
    assert client.get(f"/incidents/{first.json()['id']}").json()["duplicates"] == 1


def test_different_endpoint_is_a_different_incident(client):
    a = client.post("/incidents", json=ALERT).json()["id"]
    b = client.post("/incidents", json={**ALERT, "endpoint": "POST /transfers"}).json()["id"]
    assert a != b


def test_fingerprint_ignores_trace_and_numbers():
    assert fingerprint(ALERT) == fingerprint({**ALERT, "trace_id": "other", "message": "환율 DB 타임아웃 (3초)"})


def test_input_validation(client):
    assert client.post("/incidents", json={**ALERT, "unknown": 1}).status_code == 422
    assert client.post("/incidents", json={**ALERT, "message": "x" * 3000}).status_code == 422
    assert client.post("/incidents", json={k: v for k, v in ALERT.items() if k != "service"}).status_code == 422


# ── 워커: 처리, 중단 후 재처리, 시도 상한 ────────────────────────

def test_worker_processes_and_moves_to_verification(r):
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    worker = Worker(store, "w1", lambda inc: {"cause": "fx.py", "endpoint": inc["payload"]["endpoint"]})
    assert worker.run_once(block_ms=10) == incident_id
    got = store.get(incident_id)
    assert got["state"] == "awaiting_verification" and got["result"]["cause"] == "fx.py"
    assert [h["to"] for h in got["history"]] == ["received", "analyzing", "awaiting_verification"]
    assert r.xpending("incidents", "workers")["pending"] == 0  # 확인(ack) 완료


def test_worker_crash_does_not_lose_incident(r):
    # 워커 1이 메시지를 가져간 뒤 확인하지 못하고 죽음 → 워커 2가 회수해서 처리
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))

    def crash(_):
        raise SystemExit("워커 1 중단")

    w1 = Worker(store, "w1", crash, claim_idle_ms=0)
    with pytest.raises(SystemExit):
        w1.run_once(block_ms=10)
    assert store.get(incident_id)["state"] == "analyzing"
    assert r.xpending("incidents", "workers")["pending"] == 1  # 확인 안 된 채 남아 있음

    w2 = Worker(store, "w2", lambda inc: {"cause": "fx.py"}, claim_idle_ms=0)
    assert w2.run_once(block_ms=10) == incident_id
    got = store.get(incident_id)
    assert got["state"] == "awaiting_verification" and got["attempts"] == 2
    assert r.xpending("incidents", "workers")["pending"] == 0


def test_processor_error_is_retried_then_failed(r):
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))

    def boom(_):
        raise RuntimeError("LLM 시간 초과")

    worker = Worker(store, "w1", boom, max_attempts=2, claim_idle_ms=0)
    for _ in range(3):
        worker.run_once(block_ms=10)
    got = store.get(incident_id)
    assert got["state"] == "failed" and r.xpending("incidents", "workers")["pending"] == 0
    assert any("처리 실패" in h["note"] for h in got["history"])


def test_idle_worker_returns_none(r):
    assert Worker(IncidentStore(r), "w1", lambda inc: {}).run_once(block_ms=10) is None


# ── 상태 전이: 정해진 순서로만 ──────────────────────────────────

def _to_awaiting_verification(store):
    incident_id, _ = store.create(dict(ALERT))
    Worker(store, "w1", lambda inc: {"cause": "x"}).run_once(block_ms=10)
    return incident_id


# Day 13: 사람의 결정은 메신저 버튼으로만 받는다 (REST /verify·/approve·/reject 삭제). 전이 규칙은 저장소로 직접 확인하고,
# API 경로(버튼·배포 토큰)는 tests/test_agent_worker.py·tests/test_guardrails.py가 확인한다.

def test_full_happy_path(r):
    store = IncidentStore(r)
    incident_id = _to_awaiting_verification(store)
    for target, actor in ((State.AWAITING_APPROVAL, "kim"), (State.APPROVED, "lee"), (State.DEPLOYED, "deployer")):
        store.transition(incident_id, target, actor)
        assert store.state(incident_id) == target


@pytest.mark.parametrize("target", [State.APPROVED, State.DEPLOYED])
def test_cannot_skip_verification(r, target):
    store = IncidentStore(r)
    incident_id = _to_awaiting_verification(store)
    with pytest.raises(InvalidTransition):  # 검증 없이 승인·반영 불가
        store.transition(incident_id, target, "kim")


def test_cannot_deploy_without_approval(r):
    store = IncidentStore(r)
    incident_id = _to_awaiting_verification(store)
    store.transition(incident_id, State.AWAITING_APPROVAL, "kim")
    with pytest.raises(InvalidTransition):
        store.transition(incident_id, State.DEPLOYED, "deployer")


def test_transition_of_unknown_incident_raises_keyerror(r):
    # REST 경로 삭제(Day 13)로 이 경로를 부르던 테스트가 없어졌다 → 뮤테이션 대상(store.transition)을 직접 확인
    with pytest.raises(KeyError):
        IncidentStore(r).transition("0123456789ab", State.ANALYZING, "w1")


def test_actors_lists_who_moved_to_a_state(r):
    # '검증자 ≠ 승인자' 판정이 쓰는 store.actors (REST 테스트가 하던 확인을 저장소 수준으로)
    store = IncidentStore(r)
    incident_id = _to_awaiting_verification(store)
    store.transition(incident_id, State.AWAITING_APPROVAL, "kim")
    assert store.actors(incident_id, State.AWAITING_APPROVAL) == {"kim"}
    # 그 상태에서 남긴 메모의 주체도 포함된다 (to가 같으므로). 승인 거부 쪽으로 틀리는 보수적 동작이라 그대로 둔다
    store.note(incident_id, "lee", "메모")
    assert store.actors(incident_id, State.AWAITING_APPROVAL) == {"kim", "lee"}
    assert store.actors(incident_id, State.APPROVED) == set()


def test_rejected_is_final(r):
    store = IncidentStore(r)
    incident_id = _to_awaiting_verification(store)
    store.transition(incident_id, State.REJECTED, "kim", "원인 분석이 틀림")
    with pytest.raises(InvalidTransition):
        store.transition(incident_id, State.AWAITING_APPROVAL, "kim")


def test_unknown_incident_404(client, r):
    assert client.get("/incidents/0123456789ab").status_code == 404
    with_buttons = TestClient(create_app(r, token=TOKEN, action_secret="s" * 40, callback_hosts={"testclient"}, button_roles={"verify": {"k" * 26, "l" * 26}, "approve": {"k" * 26, "l" * 26}}), headers=AUTH)   # 버튼 처리 켠 상태에서 404
    r = with_buttons.post("/incidents/0123456789ab/mattermost", json={
        "user_id": "a" * 26, "user_name": "kim", "post_id": "p" * 26,
        "context": {"id": "0123456789ab", "action": "verify", "token": "0" * 64}})
    assert r.status_code == 200 and r.json()["sfa_status"] == 404     # Mattermost는 200일 때만 응답을 쓴다


def test_transition_table_has_no_shortcut_to_deploy():
    # 반영으로 갈 수 있는 상태는 승인 하나뿐이어야 한다
    assert [s for s, targets in TRANSITIONS.items() if State.DEPLOYED in targets] == [State.APPROVED]
    with pytest.raises(InvalidTransition):
        from secure_fin_agent.orchestrator.states import check
        check(State.RECEIVED, State.DEPLOYED)


# ── 경합: 스레드 타이밍이 아니라 커밋 직전 훅으로 결정적으로 재현 ──────────
# (처음 테스트는 스레드 20개로 동시 접수했지만, 실제로 겹치지 않아 WATCH를 빼도 통과했다 — Day 9 검토에서 재현)

def test_racing_duplicate_during_create_is_merged(r):
    store = IncidentStore(r)
    store.ensure_group()
    other = IncidentStore(r)
    seen = []

    def race(where):
        if where == "create" and not seen:  # 첫 접수가 커밋하기 직전에 같은 알림이 먼저 접수를 끝냄
            seen.append(other.create(dict(ALERT))[0])

    store._before_commit = race
    first = store.create(dict(ALERT))
    assert first == (seen[0], False)          # 재시도에서 먼저 끝난 장애를 보고 중복으로 합친다
    assert r.xlen("incidents") == 1


def test_racing_decisions_only_one_wins(r):
    store = IncidentStore(r)
    incident_id = _to_awaiting_verification(store)
    store.transition(incident_id, State.AWAITING_APPROVAL, "kim")
    other = IncidentStore(r)

    def race(where):
        store._before_commit = None
        other.transition(incident_id, State.REJECTED, "lee")  # 승인 커밋 직전에 반려가 먼저 들어옴

    store._before_commit = race
    with pytest.raises(InvalidTransition):
        store.transition(incident_id, State.APPROVED, "park")
    assert store.get(incident_id)["state"] == "rejected"


# ── 처리를 막는 메시지 (Day 9 검토에서 재현: 회수하는 워커마다 죽음) ────────

def test_crash_after_transition_before_ack_does_not_poison(r):
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    w1 = Worker(store, "w1", lambda inc: {"cause": "x"}, claim_idle_ms=0)
    real_ack = r.xack
    r.xack = lambda *a: (_ for _ in ()).throw(SystemExit("확인 직전 중단"))
    with pytest.raises(SystemExit):
        w1.run_once(block_ms=10)
    r.xack = real_ack
    assert store.get(incident_id)["state"] == "awaiting_verification"
    assert r.xpending("incidents", "workers")["pending"] == 1
    w2 = Worker(store, "w2", lambda inc: pytest.fail("이미 처리된 장애를 다시 처리하면 안 됨"), claim_idle_ms=0)
    assert w2.run_once(block_ms=10) == incident_id   # 죽지 않고
    assert r.xpending("incidents", "workers")["pending"] == 0  # 확인만 한다
    assert store.get(incident_id)["state"] == "awaiting_verification"


def test_redelivered_message_after_human_decision_is_acked(r):
    store = IncidentStore(r)
    incident_id = _to_awaiting_verification(store)
    store.transition(incident_id, State.AWAITING_APPROVAL, "kim")
    r.xadd("incidents", {"id": incident_id})  # 같은 장애 메시지가 다시 들어옴
    assert Worker(store, "w9", lambda inc: pytest.fail("처리하면 안 됨")).run_once(block_ms=10) == incident_id
    assert store.get(incident_id)["state"] == "awaiting_approval"


def test_message_for_missing_incident_is_acked(r):
    store = IncidentStore(r)
    store.ensure_group()
    r.xadd("incidents", {"id": "0123456789ab"})
    Worker(store, "w1", lambda inc: {}).run_once(block_ms=10)
    assert r.xpending("incidents", "workers")["pending"] == 0


def test_crash_before_analyzing_then_attempt_cap_reaches_failed(r):
    # 시도 횟수만 올리고 '분석 중'으로 바꾸기 전에 죽기를 반복 → 접수 상태에서 상한 초과 → 실패 (전에는 전이 오류로 죽음)
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    r.hset(f"incident:{incident_id}", "attempts", 3)
    Worker(store, "w1", lambda inc: {}, max_attempts=3).run_once(block_ms=10)
    assert store.get(incident_id)["state"] == "failed"


def test_default_heartbeat_keeps_claim_idle_safe(r):
    # Day 17: 회수 대기는 Agent 처리 시간이 아니라 하트비트 간격으로 정한다 (하트비트가 두 번 늦어도 회수되지 않게)
    w = Worker(IncidentStore(r), "w", lambda inc: {})
    assert w.heartbeat_s * 1000 * 3 <= w.claim_idle_ms <= 5 * 60_000
    assert w.max_processing_s >= 15 * 60          # LLM 호출 하나의 시간 제한(900초)보다 길게
    with pytest.raises(ValueError):
        Worker(IncidentStore(r), "w", lambda inc: {}, claim_idle_ms=60_000, heartbeat_s=30)


# ── Day 17: 하트비트·빠른 재시도·메모 원자화 ─────────────────────────

def test_heartbeat_keeps_long_processing_from_being_reclaimed(r):
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    w2 = Worker(store, "w2", lambda inc: pytest.fail("처리 중인 장애를 회수하면 안 됨"), claim_idle_ms=300, heartbeat_s=0.05)
    seen = []

    def slow(inc):
        time.sleep(0.6)                               # 회수 대기(0.3초)보다 오래 처리
        seen.append(w2.run_once(block_ms=10))         # 처리 도중 다른 워커가 회수를 시도
        return {"cause": "x"}

    w1 = Worker(store, "w1", slow, claim_idle_ms=300, heartbeat_s=0.05)
    assert w1.run_once(block_ms=10) == incident_id
    assert seen == [None]
    assert store.get(incident_id)["state"] == "awaiting_verification"
    assert r.xpending("incidents", "workers")["pending"] == 0


def test_without_heartbeat_the_same_setup_is_reclaimed(r):
    # 대조군: 처리 시간 상한을 넘겨 하트비트가 멈추면 다른 워커가 회수한다 (위 테스트가 하트비트 덕분에 통과함을 보임)
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    w2 = Worker(store, "w2", lambda inc: {"cause": "w2"}, claim_idle_ms=300, heartbeat_s=0.05)
    seen = []

    def slow(inc):
        time.sleep(0.6)
        seen.append(w2.run_once(block_ms=10))
        return {"cause": "w1"}

    w1 = Worker(store, "w1", slow, claim_idle_ms=300, heartbeat_s=0.05, max_processing_s=0.01)
    assert w1.run_once(block_ms=10) == incident_id
    got = store.get(incident_id)
    assert seen == [incident_id] and got["result"] == {"cause": "w2"}   # 먼저 끝낸 w2만 반영, w1은 전이 충돌로 확인만
    assert r.xpending("incidents", "workers")["pending"] == 0


def test_tool_error_is_retried_without_waiting_claim_idle(r):
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    calls = []

    def flaky(inc):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("LLM 연결 끊김")
        return {"cause": "x"}

    w = Worker(store, "w1", flaky, claim_idle_ms=10 * 60_000, retry_idle_ms=400, heartbeat_s=0.1)
    w.run_once(block_ms=10)
    assert w.run_once(block_ms=10) is None            # retry_idle_ms 전에는 다시 잡지 않음
    time.sleep(0.5)
    assert w.run_once(block_ms=10) == incident_id     # 회수 대기(10분)를 기다리지 않고 다시 시도
    got = store.get(incident_id)
    assert got["state"] == "awaiting_verification" and got["attempts"] == 2


def test_note_is_skipped_when_state_changed_in_between(r):
    # Day 13 검토: 상태를 읽고 메모를 쓰는 사이 결정이 끼면 결정 상태의 메모가 남았다 (감사 검사가 위조로 판정)
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    store.transition(incident_id, State.ANALYZING, "w1")
    fired = []

    def race(where):
        if where == "note" and not fired:
            fired.append(1)
            store._before_commit = None
            store.transition(incident_id, State.AWAITING_VERIFICATION, "w2", result={"cause": "x"})
            store._before_commit = race

    store._before_commit = race
    assert store.note(incident_id, "w1", "처리 실패", only_in=frozenset({State.RECEIVED, State.ANALYZING})) is False
    store._before_commit = None
    assert not any(h["from"] == h["to"] for h in store.get(incident_id)["history"])
    assert store.note(incident_id, "w1", "메모") is True             # 조건 없으면 지금 상태로 남긴다
    assert store.note("000000000000", "w1", "메모") is False         # 없는 장애


# ── 중복 판단 ─────────────────────────────────────────────

def test_finished_incident_recurrence_creates_new(client, r):
    store = IncidentStore(r)
    first = _to_awaiting_verification(store)
    store.transition(first, State.REJECTED, "kim")
    res = client.post("/incidents", json=ALERT)
    assert res.status_code == 201 and res.json()["recurrence_of"] == first  # 끝난 장애의 재발은 묻히지 않는다


def test_higher_severity_escalates_existing(client):
    low = {**ALERT, "severity": "medium"}
    incident_id = client.post("/incidents", json=low).json()["id"]
    client.post("/incidents", json={**low, "severity": "critical"})
    got = client.get(f"/incidents/{incident_id}").json()
    assert got["payload"]["severity"] == "critical" and any("심각도 상승" in h["note"] for h in got["history"])


def test_fingerprint_field_boundaries_do_not_collide():
    a = {**ALERT, "service": "a|b", "error_type": "c"}
    b = {**ALERT, "service": "a", "error_type": "b|c"}
    assert fingerprint(a) != fingerprint(b)


def test_fingerprint_normalizes_path_ids_but_keeps_status_in_error_type():
    assert fingerprint({**ALERT, "endpoint": "GET /accounts/123/balance"}) == \
        fingerprint({**ALERT, "endpoint": "GET /accounts/456/balance"})
    assert fingerprint({**ALERT, "error_type": "HTTP500"}) != fingerprint({**ALERT, "error_type": "HTTP404"})


# ── 인증·입력 ─────────────────────────────────────────────

def test_api_requires_token(r):
    c = TestClient(create_app(r, token=TOKEN))
    assert c.post("/incidents", json=ALERT).status_code == 401
    assert c.post("/incidents", json=ALERT, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/health").status_code == 401
    assert c.get("/docs").status_code in (401, 404) and c.get("/openapi.json").status_code in (401, 404)


def test_api_refuses_to_start_without_token(r):
    with pytest.raises(RuntimeError, match="API_TOKEN"):
        create_app(r, token="")


def test_incident_id_format_is_validated(client):
    assert client.get("/incidents/abc:history").status_code == 422
    assert client.get("/incidents/abc:history/audit").status_code == 422


def test_details_size_limited(client):
    assert client.post("/incidents", json={**ALERT, "details": {"x": "a" * 9000}}).status_code == 422


def test_rest_decision_endpoints_are_gone(client, r):
    # Day 13: 본문의 actor를 믿던 경로. API 토큰 하나로 "kim" 검증 → "lee" 승인이 됐다 (검증자 ≠ 승인자 우회)
    incident_id = _to_awaiting_verification(IncidentStore(r))
    for path in ("verify", "approve", "reject"):
        assert client.post(f"/incidents/{incident_id}/{path}", json={"actor": "kim"}).status_code in (404, 405)


# ── 뮤테이션 테스트(Day 10 늦은 검토)에서 살아남은 변형을 잡는 테스트 ─────────
# 각 테스트 위 주석: 어떤 변형이 살아남았는지. 테스트가 없으면 그 코드를 바꿔도 아무도 모른다.

def test_fingerprint_distinguishes_service_and_message_text():
    # 살아남음: 지문에서 service·message를 빼도 통과 → 다른 서비스의 장애가 하나로 합쳐질 수 있었다
    assert fingerprint(ALERT) != fingerprint({**ALERT, "service": "fx-service"})
    assert fingerprint(ALERT) != fingerprint({**ALERT, "message": "계좌 DB 타임아웃 (12초)"})
    assert len(fingerprint(ALERT)) == 32


def test_dedupe_key_expires(r):
    # 살아남음: 중복 판단 키의 TTL을 없애도 통과 → 키가 영원히 남는다 (메모리 상한 noeviction이면 결국 쓰기 거부)
    IncidentStore(r).create(dict(ALERT))
    assert 0 < r.ttl(f"dedupe:{fingerprint(ALERT)}") <= 600


def test_stream_length_is_capped(r, monkeypatch):
    # 살아남음: 스트림 길이 상한(maxlen)을 없애도 통과 → 처리 끝난 메시지가 끝없이 쌓인다
    import secure_fin_agent.orchestrator.store as store_mod
    monkeypatch.setattr(store_mod, "STREAM_MAXLEN", 10)
    store = IncidentStore(r)
    for i in range(300):
        store.create({**ALERT, "service": f"svc-{i}"})
    assert r.xlen("incidents") < 300   # 근사 상한(approximate)이라 정확히 10은 아니다


def test_history_records_actor_from_and_note(r):
    # 살아남음: 이력의 주체·이전 상태·메모를 None으로 바꿔도 통과 → 감사 기록이 비어도 몰랐다
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    Worker(store, "w1", lambda inc: {"cause": "x"}).run_once(block_ms=10)
    h = store.get(incident_id)["history"]
    assert [(x["from"], x["to"], x["actor"]) for x in h] == [
        (None, "received", "intake"), ("received", "analyzing", "w1"), ("analyzing", "awaiting_verification", "w1")]
    assert h[0]["note"] == "" and h[1]["note"] == "시도 1" and h[2]["note"] == "분석 완료"


def test_processing_failure_note_keeps_state_and_actor(r):
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    Worker(store, "w1", lambda inc: (_ for _ in ()).throw(RuntimeError("x"))).run_once(block_ms=10)
    last = store.get(incident_id)["history"][-1]
    assert (last["from"], last["to"], last["actor"]) == ("analyzing", "analyzing", "w1")
    assert "처리 실패" in last["note"]


def test_recurrence_is_noted_in_history(client, r):
    store = IncidentStore(r)
    first = _to_awaiting_verification(store)
    store.transition(first, State.REJECTED, "kim")
    new_id = client.post("/incidents", json=ALERT).json()["id"]
    assert first in store.get(new_id)["history"][0]["note"]


def test_same_severity_duplicate_does_not_escalate(client):
    # 살아남음: 심각도 비교 > 를 >= 로 바꿔도 통과 → 같은 심각도 중복마다 '심각도 상승' 이력이 쌓인다
    incident_id = client.post("/incidents", json=ALERT).json()["id"]
    client.post("/incidents", json={**ALERT, "trace_id": "x2"})
    got = client.get(f"/incidents/{incident_id}").json()
    assert not any("심각도 상승" in h["note"] for h in got["history"])


def test_last_allowed_attempt_still_processes(r):
    # 살아남음: 시도 상한 비교 > 를 >= 로 바꿔도 통과 → 상한 3이면 실제로는 2번만 시도
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    r.hset(f"incident:{incident_id}", "attempts", 2)
    Worker(store, "w1", lambda inc: {"cause": "x"}, max_attempts=3).run_once(block_ms=10)
    assert store.get(incident_id)["state"] == "awaiting_verification"


def test_default_attempt_cap_is_three(r):
    # 살아남음: 기본 상한 3을 4로 바꿔도 통과
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    worker = Worker(store, "w1", lambda inc: (_ for _ in ()).throw(RuntimeError("x")), claim_idle_ms=0)
    for _ in range(4):
        worker.run_once(block_ms=10)
    got = store.get(incident_id)
    assert got["state"] == "failed" and got["history"][-1]["actor"] == "w1"
    assert got["history"][-1]["note"] == "시도 3회 초과"


def test_message_for_finished_incident_does_not_count_attempt(r):
    # 살아남음: '워커 단계가 아니면 확인만' 조건의 or를 and로 바꿔도 통과 (뒤의 전이 검사가 대신 막음) → 시도 수가 올라간다
    store = IncidentStore(r)
    incident_id = _to_awaiting_verification(store)
    r.xadd("incidents", {"id": incident_id})
    Worker(store, "w9", lambda inc: pytest.fail("처리하면 안 됨")).run_once(block_ms=10)
    assert store.get(incident_id)["attempts"] == 1


def test_worker_takes_one_new_message_at_a_time(r):
    # 살아남음: 새 메시지를 한 번에 2개 읽어도 통과 → 두 번째는 처리되지 않은 채 이 워커에 잡혀 회수 대기(15분) 동안 멈춘다
    store = IncidentStore(r)
    store.create(dict(ALERT))
    store.create({**ALERT, "service": "other"})
    Worker(store, "w1", lambda inc: {"cause": "x"}).run_once(block_ms=10)
    assert r.xpending("incidents", "workers")["pending"] == 0


def test_worker_reclaims_one_abandoned_message_at_a_time(r):
    # 살아남음: 회수를 한 번에 2개 해도 통과 → 처리하지 않은 두 번째 메시지의 대기 시간이 초기화돼 회수가 늦어진다
    store = IncidentStore(r)
    store.create(dict(ALERT))
    store.create({**ALERT, "service": "other"})
    store.ensure_group()
    r.xreadgroup("workers", "dead", {"incidents": ">"}, count=2)   # 죽은 워커가 2개를 잡고 있음
    Worker(store, "w2", lambda inc: {"cause": "x"}, claim_idle_ms=0).run_once(block_ms=10)
    owners = [p["consumer"] for p in r.xpending_range("incidents", "workers", "-", "+", 10)]
    assert owners == ["dead"]


def test_state_changed_between_check_and_transition_is_acked(r, monkeypatch):
    # 살아남음: 이 경로의 확인(ack)을 빼도 통과 → 워커가 상태를 본 직후 사람이 실패 처리하면 메시지가 영영 남는다
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    r.hset(f"incident:{incident_id}", "state", "failed")           # 그 사이 상태가 바뀜
    monkeypatch.setattr(store, "state", lambda _id: State.RECEIVED)  # 워커는 바뀌기 전 상태를 봤다
    Worker(store, "w1", lambda inc: pytest.fail("처리하면 안 됨")).run_once(block_ms=10)
    assert r.xpending("incidents", "workers")["pending"] == 0


def test_worker_waits_on_empty_queue_instead_of_spinning(r, monkeypatch):
    # 살아남음(뮤테이션): xreadgroup의 block 값을 지워도 통과했다. 그러면 빈 큐에서 대기 없이 바로 돌아와
    # 상시 루프가 공용 서버의 Redis를 쉬지 않고 두드린다
    store = IncidentStore(r)
    store.ensure_group()
    seen = []
    real = r.xreadgroup
    monkeypatch.setattr(r, "xreadgroup", lambda *a, **kw: seen.append(kw.get("block")) or real(*a, **kw))
    assert Worker(store, "w1", lambda inc: {}).run_once(block_ms=37) is None
    assert seen == [37]
    Worker(store, "w1", lambda inc: {}).run_once()
    assert seen[-1] == 1000


def test_retry_delay_counts_from_failure_not_last_heartbeat(r):
    # Day 17 검토에서 재현: 처리가 하트비트 간격에 가깝게 걸린 뒤 실패하면 대기 시간이 이미 커서 곧바로 다시 시도했다 (간격 8ms)
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))

    def slow_fail(inc):
        time.sleep(0.5)
        raise RuntimeError("도구 오류")

    # 처리 시간 상한을 넘겨 하트비트가 멈춘 뒤 실패: 마지막 전달 시점부터 재면 대기 시간이 이미 재시도 대기(0.2초)를 넘는다
    w = Worker(store, "w1", slow_fail, claim_idle_ms=10 * 60_000, heartbeat_s=0.05, retry_idle_ms=200,
               max_processing_s=0.01)
    w.run_once(block_ms=10)
    assert w.run_once(block_ms=10) is None            # 실패 직후에는 다시 잡지 않음
    assert store.get(incident_id)["attempts"] == 1


def test_heartbeat_does_not_take_back_a_message_reclaimed_by_another_worker(r):
    # Day 17 검토에서 재현: 소유 확인과 claim 사이에 다른 워커가 회수하면 되가져왔다
    store = IncidentStore(r)
    store.create(dict(ALERT))
    w1 = Worker(store, "w1", lambda inc: {}, claim_idle_ms=300, heartbeat_s=0.05)
    msg_id = r.xreadgroup("workers", "w1", {"incidents": ">"}, count=1)[0][1][0][0]
    r.xclaim("incidents", "workers", "w2", 0, [msg_id], justid=True)      # w2가 방금 회수
    assert w1._touch(msg_id, int(w1.heartbeat_s * 500)) is False
    assert r.xpending_range("incidents", "workers", msg_id, msg_id, 1)[0]["consumer"] == "w2"


def test_retry_idle_must_exceed_heartbeat(r):
    with pytest.raises(ValueError):
        Worker(IncidentStore(r), "w", lambda inc: {}, heartbeat_s=30, retry_idle_ms=30_000)


# ── Day 23: 뮤테이션 3차(Day 18)에서 남긴 공백 중 안전 관련 (판정표 eval/mutation/verdicts-day18.yaml의 사유 코드) ──

def test_worker_failure_note_is_not_written_after_someone_else_moved_the_incident(r):
    # NOTE_ONLY_IN: 처리 중에 다른 워커가 결과를 반영한 뒤 처리 함수가 예외를 던진다.
    # 워커가 only_in을 넘기지 않으면 '검증 대기' 상태에 실패 메모가 남는다 (Day 13 감사 검사가 위조로 판정한 경우)
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))

    def overtaken(_):
        store.transition(incident_id, State.AWAITING_VERIFICATION, "w2", "분석 완료", result={"cause": "x"})
        raise RuntimeError("늦게 실패")

    Worker(store, "w1", overtaken).run_once(block_ms=10)
    got = store.get(incident_id)
    assert got["state"] == "awaiting_verification"
    assert not any(h["from"] == h["to"] for h in got["history"])   # 상태가 그대로인 메모 줄이 없다


def test_transition_without_result_keeps_the_existing_result(r):
    # RESULT_OVERWRITE: 승인 단계 전이(결과 없음)가 분석 결과를 null로 덮어쓰지 않는다
    store = IncidentStore(r)
    incident_id, _ = store.create(dict(ALERT))
    Worker(store, "w1", lambda inc: {"cause": "fx.py"}).run_once(block_ms=10)
    store.transition(incident_id, State.AWAITING_APPROVAL, "kim")
    assert store.get(incident_id)["result"] == {"cause": "fx.py"}

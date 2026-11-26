"""Day 9: 장애 접수 API·큐·상태 전이 테스트 (fakeredis). 완료 기준:
같은 장애를 두 번 접수해도 한 번 처리되고, 워커를 죽였다 살려도 장애가 사라지지 않는다.
"""
import threading

import fakeredis
import pytest
from fastapi.testclient import TestClient

from secure_fin_agent.orchestrator.app import create_app
from secure_fin_agent.orchestrator.states import TRANSITIONS, InvalidTransition, State
from secure_fin_agent.orchestrator.store import IncidentStore, fingerprint
from secure_fin_agent.orchestrator.worker import Worker

ALERT = {"service": "fin-service", "error_type": "RuntimeError", "endpoint": "POST /transfers/overseas",
         "message": "환율 DB 타임아웃 (12초)", "severity": "critical", "trace_id": "abc123"}


@pytest.fixture
def r():
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def client(r):
    return TestClient(create_app(r))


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


def test_concurrent_duplicates_create_one_incident(r):
    store = IncidentStore(r)
    store.ensure_group()
    ids, barrier = [], threading.Barrier(20)

    def submit():
        barrier.wait()
        ids.append(store.create(dict(ALERT))[0])

    threads = [threading.Thread(target=submit) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(ids)) == 1 and r.xlen("incidents") == 1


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


def test_full_happy_path(client, r):
    incident_id = _to_awaiting_verification(IncidentStore(r))
    for path, state in (("verify", "awaiting_approval"), ("approve", "approved"), ("deploy", "deployed")):
        res = client.post(f"/incidents/{incident_id}/{path}", json={"actor": "kim"})
        assert res.status_code == 200 and res.json()["state"] == state


@pytest.mark.parametrize("path", ["approve", "deploy"])
def test_cannot_skip_verification(client, r, path):
    incident_id = _to_awaiting_verification(IncidentStore(r))
    res = client.post(f"/incidents/{incident_id}/{path}", json={"actor": "kim"})
    assert res.status_code == 409  # 검증 없이 승인·반영 불가


def test_cannot_deploy_without_approval(client, r):
    incident_id = _to_awaiting_verification(IncidentStore(r))
    client.post(f"/incidents/{incident_id}/verify", json={"actor": "kim"})
    assert client.post(f"/incidents/{incident_id}/deploy", json={"actor": "deployer"}).status_code == 409


def test_rejected_is_final(client, r):
    incident_id = _to_awaiting_verification(IncidentStore(r))
    client.post(f"/incidents/{incident_id}/reject", json={"actor": "kim", "note": "원인 분석이 틀림"})
    assert client.post(f"/incidents/{incident_id}/verify", json={"actor": "kim"}).status_code == 409


def test_unknown_incident_404(client):
    assert client.get("/incidents/nope").status_code == 404
    assert client.post("/incidents/nope/verify", json={"actor": "kim"}).status_code == 404


def test_transition_table_has_no_shortcut_to_deploy():
    # 반영으로 갈 수 있는 상태는 승인 하나뿐이어야 한다
    assert [s for s, targets in TRANSITIONS.items() if State.DEPLOYED in targets] == [State.APPROVED]
    with pytest.raises(InvalidTransition):
        from secure_fin_agent.orchestrator.states import check
        check(State.RECEIVED, State.DEPLOYED)


def test_concurrent_transitions_only_one_wins(r):
    store = IncidentStore(r)
    incident_id = _to_awaiting_verification(store)
    store.transition(incident_id, State.AWAITING_APPROVAL, "kim")
    results, barrier = [], threading.Barrier(2)

    def act(target):
        barrier.wait()
        try:
            store.transition(incident_id, target, "x")
            results.append(target)
        except InvalidTransition:
            pass

    threads = [threading.Thread(target=act, args=(t,)) for t in (State.APPROVED, State.REJECTED)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 1  # 승인과 반려가 동시에 와도 하나만

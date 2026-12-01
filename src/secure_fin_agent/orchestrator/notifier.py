"""승인 요청 게시 (Day 19: 접수 API 안에서 돈다).

왜 접수 API로 옮겼나 (Day 19 적대적 검토, 서버에서 재현): 호스트에서 docker 내부망의 접수 API 컨테이너 IP로 요청이 닿는다
(internal 네트워크는 바깥으로 나가는 것만 막는다). 실행기가 버튼 토큰 서명 키를 가지면, 실행기를 장악한 쪽이 역할 보유자의 공개 id로
콜백을 직접 불러 검증·승인을 만들 수 있었다. 이제 서명 키와 봇 토큰은 접수 API만 가진다. 실행기는 결과를 Redis에 쓰기만 한다.

알림은 '적어도 한 번'이다: 게시한 뒤에 표시(notified_상태)를 남긴다. 게시 직후 죽으면 다음 순회에서 한 번 더 보낼 수 있다 (중복 < 누락).
"""
from __future__ import annotations

import json
import logging
import urllib.request
from collections.abc import Callable

from secure_fin_agent.orchestrator import mm_message
from secure_fin_agent.orchestrator.states import State
from secure_fin_agent.orchestrator.store import IncidentStore

log = logging.getLogger(__name__)
NOTIFY_STATES = frozenset({State.AWAITING_VERIFICATION, State.FAILED})
Send = Callable[[dict], None]


def notify(store: IncidentStore, incident_id: str, send: Send, secret: str, actor: str = "api") -> bool:
    """알릴 상태이고 아직 보내지 않았으면 보낸다. 보냈으면 True. 버튼 토큰은 Redis의 결과 원문 해시에 묶는다."""
    incident = store.get(incident_id)
    if incident is None or State(incident["state"]) not in NOTIFY_STATES:
        return False
    key = f"incident:{incident_id}"
    flag = f"notified_{incident['state']}"
    if store.r.hexists(key, flag):
        return False
    try:
        send(mm_message.message(incident, secret, store.r.hget(key, "result")))
    except Exception as e:  # noqa: BLE001 — 게시 실패로 순회를 멈추지 않는다. 표시가 없으니 다음 순회에서 다시 보낸다
        store.note(incident_id, actor, f"결과 알림 실패 ({type(e).__name__})", only_in=NOTIFY_STATES)
        log.warning("알림 실패 %s: %s", incident_id, e)
        return False
    store.r.hset(key, flag, 1)
    store.note(incident_id, actor, "결과 알림 보냄", only_in=NOTIFY_STATES)
    return True


def mattermost_sender(base_url: str, bot_token: str, channel_id: str) -> Send:
    def send(body: dict) -> None:
        req = urllib.request.Request(f"{base_url}/api/v4/posts", data=json.dumps(mm_message.post(body, channel_id),
                                     ensure_ascii=False).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {bot_token}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()

    return send


def pending_notifications(store: IncidentStore) -> list[str]:
    """알림 표시 없이 알릴 상태에 있는 장애."""
    ids = []
    for key in store.r.scan_iter("incident:*", count=500):
        if key.count(":") != 1:
            continue
        state = store.r.hget(key, "state")
        if state in {s.value for s in NOTIFY_STATES} and not store.r.hexists(key, f"notified_{state}"):
            ids.append(key.split(":", 1)[1])
    return ids

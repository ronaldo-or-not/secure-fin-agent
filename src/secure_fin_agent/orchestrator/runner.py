"""[서버] Agent 워커 실행기 (Day 12). 큐에서 장애를 꺼내 Agent로 처리하고, 결과를 Mattermost에 올린다 (Day 19부터 직접).

    python -m secure_fin_agent.orchestrator.runner [--name worker-1] [--once]

환경 변수 (.env.pipeline에서 읽는다. 명령줄에 비밀값을 넣지 않는다)
- REDIS_RUNNER_PASSWORD: Redis 실행기 계정 (Day 19 ACL) + 프록시 포트(127.0.0.1:11530)
- ACTION_SECRET: 버튼 토큰 발급 (action_token.py)
- MM_BOT_TOKEN·MM_CHANNEL_ID: 결과 메시지를 봇으로 직접 올린다 (Day 19. n8n은 버튼 토큰을 보지 못한다)
- AUDIT_SECRET: 감사 로그 봉인 (audit.py, Day 13). 실행기는 앵커를 남기지 않는다 (앵커는 접수 API 볼륨)

알림은 처리 함수 안에서 보내지 않는다: 처리 함수가 끝난 뒤에 워커가 상태를 바꾸므로, 그 전에 알리면 버튼을 누를 때 아직 '분석 중'이다.
워커가 run_once()를 마치고 돌려준 장애 id의 상태를 읽어서 알린다.

알림은 '적어도 한 번'이다: 보낸 뒤에 표시(notified_상태)를 남긴다. 처음에는 표시를 먼저 남기고 보냈는데, 그 사이 실행기가 죽으면
표시만 남아 영영 다시 보내지 않았다 (Day 12 검토). 지금은 보낸 직후 죽으면 다음 시작 때 한 번 더 보낼 수 있다 (중복 메시지 < 누락).
Mattermost 게시 요청이 실패하면 알림 실패로 둔다 (표시를 남기지 않아 다음 시작 때 다시 보냄).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path

from secure_fin_agent.orchestrator import mm_message
from secure_fin_agent.orchestrator.mm_message import message
from secure_fin_agent.orchestrator.states import State
from secure_fin_agent.orchestrator.store import IncidentStore

log = logging.getLogger(__name__)

NOTIFY_STATES = frozenset({State.AWAITING_VERIFICATION, State.FAILED})
Send = Callable[[dict], None]


def notify(store: IncidentStore, incident_id: str, send: Send, secret: str) -> bool:
    """알릴 상태이고 아직 보내지 않았으면 보낸다. 보냈으면 True."""
    incident = store.get(incident_id)
    if incident is None or State(incident["state"]) not in NOTIFY_STATES:
        return False
    flag = f"notified_{incident['state']}"
    if store.r.hexists(f"incident:{incident_id}", flag):
        return False
    try:
        send(message(incident, secret))
    except Exception as e:  # noqa: BLE001 — 알림 실패로 워커를 멈추지 않는다. 표시가 없으니 다음 시작 때 다시 보낸다
        store.note(incident_id, "runner", f"결과 알림 실패 ({type(e).__name__})")
        log.warning("알림 실패 %s: %s", incident_id, e)
        return False
    store.r.hset(f"incident:{incident_id}", flag, 1)
    store.note(incident_id, "runner", "결과 알림 보냄")
    return True


def mattermost_sender(base_url: str, bot_token: str, channel_id: str) -> Send:
    """Day 19: 결과 메시지를 Mattermost에 직접 올린다 (n8n을 거치지 않음 → n8n은 버튼 토큰을 보지 못한다)."""
    def send(body: dict) -> None:
        req = urllib.request.Request(f"{base_url}/api/v4/posts", data=json.dumps(mm_message.post(body, channel_id),
                                     ensure_ascii=False).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {bot_token}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()

    return send


def webhook_sender(url: str, token: str) -> Send:
    def send(body: dict) -> None:
        req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-SFA-Token": token})
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()

    return send


def pending_notifications(store: IncidentStore) -> list[str]:
    """알림 표시 없이 알릴 상태에 있는 장애 (알림 실패·실행기 중단 후 다시 보낼 것)."""
    ids = []
    for key in store.r.scan_iter("incident:*", count=500):
        if key.count(":") != 1:
            continue
        state = store.r.hget(key, "state")
        if state in {s.value for s in NOTIFY_STATES} and not store.r.hexists(key, f"notified_{state}"):
            ids.append(key.split(":", 1)[1])
    return ids


def main(argv: list[str] | None = None) -> int:
    import redis

    from secure_fin_agent.config import PROJECT_ROOT, load_settings
    from secure_fin_agent.orchestrator.agent_processor import (
        demo_workspace,
        deployed_workspace,
        make_processor,
        ollama_runner,
    )
    from secure_fin_agent.orchestrator.audit import AuditLog
    from secure_fin_agent.orchestrator.worker import Worker

    p = argparse.ArgumentParser()
    p.add_argument("--name", default="worker-1")
    p.add_argument("--once", action="store_true", help="장애 하나만 처리하고 끝냄")
    p.add_argument("--resend", action="store_true", help="보내지 못한 알림만 다시 보내고 끝냄")
    p.add_argument("--mattermost", default="http://127.0.0.1:11520", help="Mattermost 주소 (봇이 결과 메시지를 직접 올림, Day 19)")
    p.add_argument("--deployed", type=Path, help="Day 14: 운영 배포 저장소 (작업 공간 = 그 HEAD 복제). 없으면 details.scenario 시연")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # 필요한 키만 남긴다 (배포 토큰 등은 메모리에 두지 않음). 단 같은 파일·같은 OS 사용자라 파일 자체는 읽을 수 있다 (한계, Day 13)
    wanted = ("REDIS_RUNNER_PASSWORD", "ACTION_SECRET", "AUDIT_SECRET", "MM_BOT_TOKEN", "MM_CHANNEL_ID")
    # Day 19: SFA_ENV_FILE이 있으면 그 파일만 읽는다 (scripts/run_runner_isolated.sh가 실행기용 키만 담은 파일을 붙이고
    # .env.pipeline은 샌드박스 안에서 빈 파일로 가린다)
    env_file = Path(os.environ.get("SFA_ENV_FILE") or PROJECT_ROOT / ".env.pipeline")
    env = {k: v for k, v in (line.split("=", 1) for line in env_file.read_text().splitlines()
                             if "=" in line) if k in wanted}
    client = redis.Redis(host="127.0.0.1", port=int(os.environ.get("SFA_REDIS_PORT", "11530")),
                         username="runner", password=env["REDIS_RUNNER_PASSWORD"], decode_responses=True)  # Day 19 ACL
    store = IncidentStore(client)
    secret = env["ACTION_SECRET"]
    send = mattermost_sender(args.mattermost, env["MM_BOT_TOKEN"], env["MM_CHANNEL_ID"])
    audit = AuditLog(client, env["AUDIT_SECRET"])
    for incident_id in pending_notifications(store):   # 시작할 때 못 보낸 알림부터
        log.info("다시 알림 %s: %s, 감사 %s", incident_id, notify(store, incident_id, send, secret),
                 audit.seal(incident_id).as_dict())
    if args.resend:
        return 0

    prepare = deployed_workspace(args.deployed) if args.deployed else demo_workspace
    processor = make_processor(store, args.name, prepare, ollama_runner(load_settings()["llm"]["host"]),
                               seal=audit.seal)
    worker = Worker(store, args.name, processor)
    while True:
        try:
            incident_id = worker.run_once(block_ms=5000)
        except redis.RedisError as e:   # 일시적 Redis 단절로 실행기가 끝나지 않게 (Day 17 검토). 확인 안 된 메시지는 다시 시도된다
            log.warning("Redis 오류, 5초 뒤 다시: %s", e)
            time.sleep(5)
            continue
        if incident_id:
            audit.seal(incident_id)                    # 워커가 남긴 이력(검증 대기·실패)
            sent = notify(store, incident_id, send, secret)
            log.info("처리 %s → %s, 알림 %s, 감사 %s", incident_id, store.state(incident_id), sent,
                     audit.seal(incident_id).as_dict())
            if args.once:
                return 0


if __name__ == "__main__":
    raise SystemExit(main())

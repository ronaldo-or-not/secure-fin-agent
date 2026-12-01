"""[서버] Agent 워커 실행기 (Day 12). 큐에서 장애를 꺼내 Agent로 처리하고 결과를 Redis에 쓴다.
승인 요청 게시는 Day 19부터 접수 API 안(notifier.py)에서 한다: 실행기는 버튼 토큰 서명 키·봇 토큰을 갖지 않는다.

    python -m secure_fin_agent.orchestrator.runner [--name worker-1] [--once]

환경 변수 (.env.pipeline에서 읽는다. 명령줄에 비밀값을 넣지 않는다)
- REDIS_RUNNER_PASSWORD: Redis 실행기 계정 (Day 19 ACL) + 프록시 포트(127.0.0.1:11530)
- AUDIT_SECRET: 감사 로그 봉인 (audit.py, Day 13). 실행기는 앵커를 남기지 않는다 (앵커는 접수 API 볼륨)

알림(승인 요청 게시)은 접수 API의 notifier가 Redis 상태를 보고 보낸다 (notifier.py). 실행기는 처리 뒤 이력을 봉인만 한다.
"""
from __future__ import annotations

import argparse
import logging
import os
import time
from pathlib import Path

from secure_fin_agent.orchestrator.store import IncidentStore

log = logging.getLogger(__name__)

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
    p.add_argument("--deployed", type=Path, help="Day 14: 운영 배포 저장소 (작업 공간 = 그 HEAD 복제). 없으면 details.scenario 시연")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # 필요한 키만 남긴다 (배포 토큰 등은 메모리에 두지 않음). 단 같은 파일·같은 OS 사용자라 파일 자체는 읽을 수 있다 (한계, Day 13)
    # Day 19: 버튼 토큰 서명 키·봇 토큰은 접수 API만 가진다 (승인 요청 게시는 notifier.py, 접수 API 안)
    wanted = ("REDIS_RUNNER_PASSWORD", "AUDIT_SECRET")
    # Day 19: SFA_ENV_FILE이 있으면 그 파일만 읽는다 (scripts/run_runner_isolated.sh가 실행기용 키만 담은 파일을 붙이고
    # .env.pipeline은 샌드박스 안에서 빈 파일로 가린다)
    env_file = Path(os.environ.get("SFA_ENV_FILE") or PROJECT_ROOT / ".env.pipeline")
    env = {k: v for k, v in (line.split("=", 1) for line in env_file.read_text().splitlines()
                             if "=" in line) if k in wanted}
    client = redis.Redis(host="127.0.0.1", port=int(os.environ.get("SFA_REDIS_PORT", "11530")),
                         username="runner", password=env["REDIS_RUNNER_PASSWORD"], decode_responses=True)  # Day 19 ACL
    store = IncidentStore(client)
    audit = AuditLog(client, env["AUDIT_SECRET"])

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
            # 워커가 남긴 이력(검증 대기·실패)을 봉인한다. 알림은 접수 API의 notifier가 Redis를 보고 보낸다
            log.info("처리 %s → %s, 감사 %s", incident_id, store.state(incident_id), audit.seal(incident_id).as_dict())
            if args.once:
                return 0


if __name__ == "__main__":
    raise SystemExit(main())

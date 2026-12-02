"""[서버] 배포 저장소의 fin-service를 띄운다. 알림은 n8n 접수 웹훅으로 헤더 토큰(X-SFA-Token)을 붙여 보낸다.

    python -m secure_fin_agent.e2e.launcher --root ~/sfa-e2e/deployed --port 11550

fin-service 코드는 고치지 않는다 (평가 작업 공간이 이 코드를 복사해 만든다). create_app이 이미 받는 alert_sender 자리에
헤더를 붙이는 전송 함수를 넣는다. 토큰을 붙여 주는 로컬 중계 서버를 따로 두면 공용 서버의 다른 사용자도 그 중계로 알림을 넣을 수 있다.
"""
from __future__ import annotations

import argparse
import sys
import threading
from pathlib import Path

N8N_ALERT = "http://127.0.0.1:11510/webhook/alert"


def header_sender(url: str, token: str):
    import httpx

    def post(payload: dict) -> None:
        try:
            httpx.post(url, json=payload, headers={"X-SFA-Token": token}, timeout=30).raise_for_status()
        except Exception as e:  # noqa: BLE001 — 스레드 안의 예외는 아무도 받지 않으므로 출력으로 남긴다
            print(f"알림 전송 실패: {type(e).__name__}", file=sys.stderr, flush=True)

    def send(payload: dict) -> None:   # 요청 처리를 막지 않게 별도 스레드 (fin-service의 send_alert와 같은 이유)
        threading.Thread(target=post, args=(payload,), daemon=True).start()

    return send


def build_app(root: Path, token: str, url: str = N8N_ALERT):
    sys.path.insert(0, str(Path(root).resolve()))
    from fin_service.main import create_app

    return create_app(alert_sender=header_sender(url, token))


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    from secure_fin_agent.config import PROJECT_ROOT

    p = argparse.ArgumentParser()
    p.add_argument("--root", type=Path, required=True)
    p.add_argument("--port", type=int, default=11550)
    args = p.parse_args(argv)
    import os
    # 이 키만 읽는다. Day 24: 격리된 배포 담당 안에서는 .env.pipeline이 가려져 있어 SFA_ENV_FILE(배포 담당용 키 파일)을 읽는다
    env_file = Path(os.environ.get("SFA_ENV_FILE") or PROJECT_ROOT / ".env.pipeline")
    token = next(line.split("=", 1)[1] for line in env_file.read_text().splitlines() if line.startswith("ALERT_WEBHOOK_TOKEN="))
    uvicorn.run(build_app(args.root, token), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()

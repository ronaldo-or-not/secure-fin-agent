"""장애 알림. 2주차에 Mattermost(Slack 호환) 웹훅 → n8n으로 연결된다.

알림에는 Agent가 원인을 추적할 수 있는 정보(추적 ID, 엔드포인트, 스택 트레이스, 직전 로그)를 담고,
외부로 나가기 전에 계좌번호를 한 번 더 마스킹한다.
"""
from __future__ import annotations

import logging
import os
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any

import httpx

from fin_service.logging_utils import log_event, mask_text

# 시스템이 만든 식별자·시각은 가리지 않는다. 16진수 trace_id(예: f88498728293)에 숫자가 10자리 넘게 이어지면
# 계좌 패턴에 걸려 가려지고, 알림과 응답·로그의 trace_id가 달라져 추적이 끊긴다 (12자리 16진수 기준 약 1.6% 확률, 시뮬레이션으로 확인).
SYSTEM_KEYS = frozenset({"trace_id", "transfer_id", "ts", "occurred_at"})


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return mask_text(value)
    if isinstance(value, dict):
        return {str(k): v if k in SYSTEM_KEYS and isinstance(v, str) else _scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value  # 숫자 값(금액 등)은 가리지 않는다. 계좌번호는 이 서비스에서 항상 문자열이다
    return mask_text(str(value))


def scrub(payload: dict[str, Any]) -> dict[str, Any]:
    """페이로드 안의 모든 문자열 값에서 계좌번호·주민등록번호 형태를 마스킹한다.

    직렬화한 JSON 문자열 전체에 마스킹을 걸면 안 된다. 정규화(NFKC)가 전각 따옴표(＂)를 '"'로 바꿔
    JSON이 깨지고, 그러면 알림 자체가 사라진다. 요청 경로도 로그에 들어가므로 사용자가 '/＂' 같은
    경로로 알림을 막을 수 있게 된다.
    """
    return _scrub(payload)


# 웹훅 전송은 별도 스레드에서 한다. 비동기 미들웨어 안에서 동기로 보내면 웹훅이 느릴 때
# 서비스 전체(이벤트 루프)가 최대 timeout만큼 멈춘다.
# 스레드 수를 제한해서 알림 폭주가 스레드 폭주로 번지지 않게 한다. 대기열이 쌓이면 알림이 늦어질 수 있다.
#
# 스레드 풀은 처음 쓸 때 만들고, 프로세스가 fork되면 자식에서 새로 만든다. 스레드는 fork를 따라가지 않아서,
# 부모가 만든 풀을 자식이 그대로 쓰면 작업이 영원히 실행되지 않는다 (알림이 조용히 사라짐).
# 서버를 import 후 fork하는 방식(예: gunicorn --preload)으로 띄우면 생기는 문제다.
_delivery: ThreadPoolExecutor | None = None
_pending: set[Future] = set()


def _executor() -> ThreadPoolExecutor:
    global _delivery
    if _delivery is None:
        _delivery = ThreadPoolExecutor(max_workers=2, thread_name_prefix="alert")
    return _delivery


def _reset_after_fork() -> None:
    global _delivery, _pending
    _delivery, _pending = None, set()


os.register_at_fork(after_in_child=_reset_after_fork)


def _deliver(payload: dict[str, Any], webhook_url: str) -> None:
    try:
        httpx.post(webhook_url, json=payload, timeout=3).raise_for_status()
    except Exception as e:  # noqa: BLE001 — 스레드 안의 예외는 아무도 받지 않으므로 전부 로그로 남긴다
        log_event("alert_delivery_failed", level=logging.ERROR, trace_id=payload.get("trace_id"),
                  error=type(e).__name__)


def flush(timeout: float = 5) -> None:
    """보내는 중인 알림이 끝날 때까지 기다린다 (테스트·종료 시)."""
    wait(list(_pending), timeout=timeout)


def send_alert(payload: dict[str, Any], webhook_url: str | None) -> None:
    log_event("alert_raised", level=logging.ERROR, severity=payload.get("severity"),
              trace_id=payload.get("trace_id"), error_type=payload.get("error_type"))
    if webhook_url:
        future = _executor().submit(_deliver, payload, webhook_url)
        _pending.add(future)
        future.add_done_callback(_pending.discard)

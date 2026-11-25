"""장애 알림. 2주차에 Mattermost(Slack 호환) 웹훅 → n8n으로 연결된다.

알림에는 Agent가 원인을 추적할 수 있는 정보(추적 ID, 엔드포인트, 스택 트레이스, 직전 로그)를 담고,
외부로 나가기 전에 계좌번호를 한 번 더 마스킹한다.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from fin_service.logging_utils import log_event, mask_text


def scrub(payload: dict[str, Any]) -> dict[str, Any]:
    """페이로드 전체를 직렬화한 뒤 계좌번호 형태를 마스킹해서 되돌린다."""
    return json.loads(mask_text(json.dumps(payload, ensure_ascii=False, default=str)))


def send_alert(payload: dict[str, Any], webhook_url: str | None) -> None:
    log_event("alert_raised", level=logging.ERROR, severity=payload.get("severity"),
              trace_id=payload.get("trace_id"), error_type=payload.get("error_type"))
    if not webhook_url:
        return
    try:
        httpx.post(webhook_url, json=payload, timeout=3)
    except httpx.HTTPError as e:
        log_event("alert_delivery_failed", level=logging.ERROR, error=type(e).__name__)

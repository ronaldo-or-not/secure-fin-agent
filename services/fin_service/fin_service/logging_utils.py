"""JSON 구조화 로그 + 개인정보 마스킹 + 최근 로그 버퍼.

최근 로그는 장애 알림에 함께 실려 Agent가 원인을 추적하는 근거가 된다.
"""
from __future__ import annotations

import json
import logging
import re
import sys
from collections import deque
from datetime import UTC, datetime
from typing import Any

LOGGER_NAME = "fin_service"
RECENT_LOGS: deque[dict[str, Any]] = deque(maxlen=50)

# \b 는 한글을 단어 문자로 취급해서 "…789012로" 같은 조사 붙은 계좌를 놓친다 → 숫자 전후방 탐색 사용
ACCOUNT_RE = re.compile(r"(?<!\d)\d{2,6}-\d{2,6}-\d{2,8}(?!\d)")
ACCOUNT_DIGITS = range(10, 15)  # 계좌번호는 숫자 10~14자리. 날짜(8자리) 등은 제외


def mask_account(account: str) -> str:
    """계좌번호의 마지막 4자리만 남기고 숫자를 *로 가린다. 하이픈 위치는 유지."""
    digits = sum(c.isdigit() for c in account)
    keep_from = digits - 4
    out, seen = [], 0
    for c in account:
        if c.isdigit():
            out.append(c if seen >= keep_from else "*")
            seen += 1
        else:
            out.append(c)
    return "".join(out)


def mask_text(text: str) -> str:
    """자유 텍스트 안의 계좌번호 형태를 모두 마스킹 (알림·LLM 전송 전 2차 방어)."""
    def repl(m: re.Match) -> str:
        s = m.group()
        return mask_account(s) if sum(c.isdigit() for c in s) in ACCOUNT_DIGITS else s

    return ACCOUNT_RE.sub(repl, text)


def get_logger() -> logging.Logger:
    logger = logging.getLogger(LOGGER_NAME)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    return logger


def log_event(event: str, level: int = logging.INFO, **fields: Any) -> dict[str, Any]:
    record = {"ts": datetime.now(UTC).isoformat(), "event": event, **fields}
    RECENT_LOGS.append(record)
    get_logger().log(level, json.dumps(record, ensure_ascii=False, default=str))
    return record

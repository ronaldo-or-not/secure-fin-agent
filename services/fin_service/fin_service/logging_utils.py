"""JSON 구조화 로그 + 개인정보 마스킹 + 최근 로그 버퍼.

최근 로그는 장애 알림에 함께 실려 Agent가 원인을 추적하는 근거가 된다.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import unicodedata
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


# 주민등록번호: 앞 6자리-뒤 7자리 (뒷자리 첫 숫자 1~8). 전부 가린다.
RRN_RE = re.compile(r"(?<!\d)\d{6}-?[1-8]\d{6}(?!\d)")
# 카드번호 4-4-4-4: 계좌 패턴(3덩어리)이 앞 12자리만 잡으면 뒤 8자리가 남는다 → 먼저 처리, 끝 4자리만 남김
CARD_RE = re.compile(r"(?<!\d)\d{4}-\d{4}-\d{4}-\d{4}(?!\d)")
# 하이픈 없는 계좌번호: 숫자만 10~14자리 연속. 타임스탬프 등 다른 긴 숫자도 가려질 수 있다 (과잉 마스킹은 허용).
DIGIT_RUN_RE = re.compile(r"(?<!\d)\d{10,14}(?!\d)")


def mask_text(text: str) -> str:
    """자유 텍스트 안의 계좌번호·주민등록번호 형태를 마스킹 (알림·LLM 전송 전 2차 방어).

    잡는 형태: 하이픈 계좌(숫자 10~14자리), 하이픈 없는 10~14자리 숫자, 주민등록번호(하이픈 유무 무관),
    카드번호(4-4-4-4). 전각 숫자·전각 하이픈은 NFKC 정규화로 반각으로 바꾼 뒤 검사한다.
    못 잡는 형태: 공백·점으로 구분한 계좌(예: '110 123 456789'). 1차 방어는 로그를 남길 때
    mask_account를 쓰는 것이고 이 함수는 놓친 것을 줄이는 2차 방어다.
    """
    def repl(m: re.Match) -> str:
        s = m.group()
        return mask_account(s) if sum(c.isdigit() for c in s) in ACCOUNT_DIGITS else s

    text = unicodedata.normalize("NFKC", text)
    text = RRN_RE.sub(lambda m: re.sub(r"\d", "*", m.group()), text)
    text = CARD_RE.sub(lambda m: mask_account(m.group()), text)
    text = ACCOUNT_RE.sub(repl, text)
    return DIGIT_RUN_RE.sub(lambda m: mask_account(m.group()), text)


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

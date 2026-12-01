"""외부 전송 전 마스킹 (고정 형식 식별자의 가명처리).

원칙
- 계좌·카드·주민등록번호·휴대폰 번호는 **자릿수·구분자 위치·전각 여부가 같은 대체값**으로 바꾼다. 모델이
  "13자리와 14자리 계좌" 같은 형식 장애를 진단할 수 있어야 하기 때문이다. 계좌·카드의 끝 4자리와 주민등록번호
  뒷자리 첫 숫자(성별·내외국인 구분)는 유지한다 (끝 4자리는 서비스 정책상 화면에 표시되는 값).
- 이메일·사설 IP·서버 계정 이름은 형식이 다른 표지 값(`…@masked.invalid`, `198.51.100.x`, `acct-<hex>`)으로 바꾼다.
- 이름·주소 같은 자유 텍스트는 가리지 않는다 (형식으로 찾을 수 없음).
- 대체값↔원값 대응표는 실행마다 새로 만들고 이 프로세스 메모리에만 둔다. 모델 응답은 경계를 확인해 대체값만 원값으로
  복원한 뒤 작업 공간에 적용한다 (수정안의 find 문자열이 실제 파일과 맞아야 한다).
- 비밀값(API 키 형태, 개인 키, 지정한 값)과 서버 주소는 대체하지 않고 **전송 자체를 거부**한다 (fail closed).
  숫자 사이의 제로폭 문자처럼 검사를 흩뜨리는 형태도 거부한다.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import unicodedata
from collections import Counter
from collections.abc import Iterable

SEP = r"[- ]"   # 구분자 (대시 변형은 _fold가 '-'로 접는다)
# 감지 순서가 중요하다: 카드·주민번호·휴대폰을 계좌 패턴보다 먼저 잡는다. 같은 구분자를 반복하도록 역참조를 쓴다.
CARD_RE = re.compile(rf"(?<![\d-])\d{{4}}({SEP}?)\d{{4}}\1\d{{4}}\1\d{{4}}(?![\d-])")
RRN_RE = re.compile(rf"(?<![\d-])\d{{6}}{SEP}?[1-8]\d{{6}}(?![\d-])")
PHONE_RE = re.compile(rf"(?<![\d+-])(?:\+82{SEP}?1[016789]|01[016789])({SEP}?)\d{{3,4}}\1\d{{4}}(?![\d-])")
ACCOUNT_RE = re.compile(rf"(?<![\d-])\d{{2,6}}({SEP})\d{{2,6}}\1\d{{2,8}}(?![\d-])")
DIGIT_RUN_RE = re.compile(r"(?<!\d)\d{10,19}(?!\d)")
SEQUENTIAL = ("0123456789", "1234567890")   # 숫자 문자 집합 리터럴 (예: c in "0123456789")
EMAIL_RE = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w-])")
PRIVATE_IP_RE = re.compile(r"(?<![\d.])(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?![\d.])")
HOME_RE = re.compile(r"(?:(?<=/home/)|(?<=/Users/)|(?<=\\Users\\))[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
ACCOUNT_DIGITS = range(10, 15)   # fin_service 정책과 같다: 구분자 있는 계좌는 숫자 10~14자리 (날짜 8자리 제외)
EMAIL_ALLOW = ("example.com", "example.org", "example.net", "masked.invalid")
DASHES = "‐‑‒–—―−﹘﹣－"
INVISIBLE = "\u200b‌‍⁠﻿­"
HIDDEN_DIGITS_RE = re.compile(rf"\d[{INVISIBLE}]+\d")
# 복원·잔존 검사 경계: 숫자형 값은 앞뒤에 숫자가, 문자형 값(acct-…, 이메일)은 앞뒤에 영숫자가 붙어 있으면 다른 값의 일부로 본다.
# 숫자형은 영문과 붙어도 같은 값이다 ('KB110123456789', 'acct_110123456789').
DIGIT_EDGE = "0-9\uff10-\uff19"
WORD_EDGE = "A-Za-z0-9_\uff10-\uff19"


def _bounded(values: Iterable[str]) -> str:
    """값마다 종류에 맞는 경계를 붙인 정규식 대안들 (긴 값부터)."""
    parts = []
    for v in sorted(values, key=len, reverse=True):
        edge = WORD_EDGE if re.search(r"[A-Za-z]", unicodedata.normalize("NFKC", v)) else DIGIT_EDGE
        parts.append(rf"(?<![{edge}]){re.escape(v)}(?![{edge}])")
    return "|".join(parts)

SECRET_PATTERNS = {
    "anthropic_key": re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    "openai_key": re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-)?[A-Za-z0-9]{32,}"),
    "google_key": re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    "github_token": re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"),
    "aws_key_id": re.compile(r"AKIA[0-9A-Z]{16}"),
    "private_key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
}


class EgressBlocked(Exception):
    """전송 거부. 메시지에는 종류만 담고 원값은 담지 않는다."""


def _digits(s: str) -> int:
    return sum(c.isdigit() for c in s)


def luhn_ok(card: str) -> bool:
    digits = [int(c) for c in card if c.isdigit()]
    total = 0
    for i, x in enumerate(reversed(digits)):
        total += x if i % 2 == 0 else (x * 2 - 9 if x * 2 > 9 else x * 2)
    return total % 10 == 0


def _hex_token(text: str, s: int, e: int) -> bool:
    """숫자열이 16진수 식별자(trace_id 'f88498728293' 등)의 일부인지: 앞뒤로 이어진 [0-9a-f] 덩어리에 a-f가 있으면 그렇다."""
    a, b = s, e
    while a > 0 and text[a - 1] in "0123456789abcdefABCDEF":
        a -= 1
    while b < len(text) and text[b] in "0123456789abcdefABCDEF":
        b += 1
    token = text[a:b]
    edge_ok = (a == 0 or not text[a - 1].isalnum()) and (b == len(text) or not text[b].isalnum())
    return edge_ok and any(c.isalpha() for c in token)


def _find(text: str, account_re: re.Pattern | None = None) -> list[tuple[int, int, str]]:
    """개인정보 위치를 한 번에 찾는다. 우선순위가 높은 규칙부터 자리를 잡고, 겹치는 낮은 순위 일치는 버린다
    (차례로 치환하면 카드 대체값의 앞 3덩어리가 다시 계좌로 잡히는 식으로 대체값이 또 바뀐다)."""
    def digits_rule(m: re.Match) -> str | None:
        s = m.group()
        if s in SEQUENTIAL or _hex_token(text, m.start(), m.end()):
            return None
        return "card" if len(s) >= 13 and luhn_ok(s) else "digits"

    rules = [(CARD_RE, lambda m: "card"), (RRN_RE, lambda m: "rrn"), (PHONE_RE, lambda m: "phone"),
             (ACCOUNT_RE, lambda m: "account" if _digits(m.group()) in ACCOUNT_DIGITS else None),
             (DIGIT_RUN_RE, digits_rule),
             (EMAIL_RE, lambda m: None if m.group().lower().rsplit("@", 1)[1] in EMAIL_ALLOW else "email"),
             (PRIVATE_IP_RE, lambda m: "ip"), (HOME_RE, lambda m: "account_name")]
    if account_re is not None:
        rules.append((account_re, lambda m: "account_name"))
    taken: list[tuple[int, int, str]] = []
    for pat, kind_of in rules:
        for m in pat.finditer(text):
            kind = kind_of(m)
            if kind is None or any(m.start() < e and s < m.end() for s, e, _ in taken):
                continue
            taken.append((m.start(), m.end(), kind))
    return sorted(taken)


def _fold(text: str) -> str:
    """글자마다 NFKC를 적용하되 한 글자로 바뀌는 경우만 바꾼다. 대시 변형은 '-'로 접는다 (위치가 원문과 1:1로 맞는다)."""
    out = []
    for c in text:
        if c in DASHES:
            out.append("-")
            continue
        n = unicodedata.normalize("NFKC", c) if ord(c) > 127 else c
        out.append(n if len(n) == 1 else c)
    return "".join(out)


def _rewiden(original: str, folded: str, surrogate: str) -> str:
    """원문에서 전각·대시 변형이던 위치는 대체값에서도 원래 글자를 쓴다 (모델이 '전각 숫자 입력' 같은 형식 장애를 볼 수 있게)."""
    if len(surrogate) != len(original):
        return surrogate
    out = []
    for o, f, c in zip(original, folded, surrogate, strict=True):
        if o == f:
            out.append(c)
        elif c == f:                          # 숫자가 아닌 위치(대시 등)는 원래 글자 그대로
            out.append(o)
        else:
            w = chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c
            out.append(w if unicodedata.normalize("NFKC", w) == c else c)
    return "".join(out)


def _luhn_fix(card: str) -> str:
    """끝 4자리 바로 앞 숫자를 바꿔 Luhn 검증이 맞게 한다. 끝 4자리는 원값 그대로."""
    digits = [int(c) for c in card if c.isdigit()]
    pos = len(digits) - 5
    for d in range(10):
        digits[pos] = d
        if luhn_ok("".join(map(str, digits))):
            break
    it = iter(digits)
    return "".join(str(next(it)) if c.isdigit() else c for c in card)


class Masker:
    """실행 1회분 마스킹. 같은 원값은 같은 대체값이 된다 (실행 안에서 일관). 스레드 안전하지 않다 (호출하는 쪽이 직렬화)."""

    def __init__(self, deny_values: Iterable[str] = (), key: bytes | None = None, account_names: Iterable[str] = ()):
        self._key = key or secrets.token_bytes(32)
        self._deny = {v for v in deny_values if v and len(v) >= 8}   # profile.MIN_DENY_LEN과 같은 기준
        names = sorted({n for n in account_names if n and len(n) >= 4}, key=len, reverse=True)
        self._account_re = (re.compile(rf"(?<![A-Za-z0-9_])(?:{'|'.join(map(re.escape, names))})(?![A-Za-z0-9_])")
                            if names else None)
        self.forward: dict[str, str] = {}
        self.reverse: dict[str, str] = {}
        self._reverse_re: re.Pattern | None = None

    # ---- 거부 검사 ----
    def check_denied(self, text: str) -> None:
        for name, pat in SECRET_PATTERNS.items():
            if pat.search(text):
                raise EgressBlocked(f"비밀값 형태 감지: {name}")
        low = text.lower()
        for v in self._deny:
            if v.lower() in low:
                raise EgressBlocked("전송 금지 값 감지 (지정 목록)")
        if HIDDEN_DIGITS_RE.search(text):
            raise EgressBlocked("숫자 사이에 보이지 않는 문자")

    # ---- 대체값 생성 ----
    def _stream(self, original: str, salt: int):
        """원값·실행 키로 정해지는 숫자열 (같은 실행에서 같은 원값 → 같은 대체값)."""
        counter = 0
        while True:
            block = hmac.new(self._key, f"{salt}:{counter}:{original}".encode(), hashlib.sha256).digest()
            yield from (b % 10 for b in block if b < 250)
            counter += 1

    def _surrogate(self, folded: str, kind: str, salt: int) -> str:
        if kind == "email":
            return f"m{self._hex(folded, salt)}@masked.invalid"
        if kind == "account_name":
            return f"acct-{self._hex(folded, salt)}"
        if kind == "ip":
            n = int(self._hex(folded, salt), 16)
            return f"198.51.100.{n % 254 + 1}"
        digits = self._stream(folded, salt)
        total = _digits(folded)
        keep_tail = 4 if kind in ("account", "card", "digits") else 0
        keep_idx = {6} if kind == "rrn" else set()
        lead = 3 if kind == "phone" and not folded.startswith("+") else (5 if kind == "phone" else 0)  # 010 / +82-1 유지
        out, seen = [], 0
        for pos, c in enumerate(folded):
            if c.isdigit():
                keep = seen >= total - keep_tail or seen in keep_idx or pos < lead
                out.append(c if keep else str(next(digits)))
                seen += 1
            else:
                out.append(c)
        s = "".join(out)
        if kind == "rrn":   # 앞 6자리는 유효한 생년월일(YYMMDD) 형태로 만든다
            yy, mm, dd = next(digits) * 10 + next(digits), next(digits) % 9 + 1, next(digits) % 9 + 10
            s = f"{yy:02d}{mm:02d}{dd:02d}" + s[6:]
        if kind == "card":
            s = _luhn_fix(s)
        return s

    def _hex(self, value: str, salt: int) -> str:
        return hmac.new(self._key, f"{salt}:{value}".encode(), hashlib.sha256).hexdigest()[:10]

    def _replace(self, original: str, folded: str, kind: str, text: str) -> str:
        if original in self.forward:
            return self.forward[original]
        for salt in range(100):
            s = _rewiden(original, folded, self._surrogate(folded, kind, salt))
            # 원문에 이미 있는 문자열을 대체값으로 쓰면 응답 복원 때 원문 값까지 바뀌므로 피한다
            if s != original and s not in self.reverse and s not in self.forward and s not in text:
                break
        else:  # pragma: no cover - 100번 연속 충돌은 사실상 없다
            raise EgressBlocked(f"대체값 생성 실패: {kind}")
        self.forward[original], self.reverse[s] = s, original
        self._reverse_re = None
        return s

    def mask(self, text: str) -> tuple[str, Counter]:
        """비밀값이 있으면 EgressBlocked. 아니면 (마스킹한 글, 종류별 대체 수)."""
        if not isinstance(text, str):
            raise EgressBlocked("메시지 내용이 문자열이 아님")
        self.check_denied(text)
        before = len(self.forward)
        counts: Counter = Counter()
        folded = _fold(text)   # 전각 숫자·대시 변형을 반각 '-'로 (글자 수 그대로) 바꾼 사본에서 찾는다
        out, pos = [], 0
        for s, e, kind in _find(folded, self._account_re):
            out.append(text[pos:s])
            out.append(self._replace(text[s:e], folded[s:e], kind, text))
            counts[kind] += 1
            pos = e
        out.append(text[pos:])
        masked = "".join(out)
        self._verify_clean(masked)
        counts["new_values"] = len(self.forward) - before
        return masked, counts

    def _verify_clean(self, masked: str) -> None:
        """마스킹한 글을 다시 검사한다: NFKC 정규화 사본에 비밀값·개인정보 형태가 남았는지, 원값이 경계 단위로 남았는지."""
        norm = unicodedata.normalize("NFKC", masked)
        if norm != masked:
            self.check_denied(norm)
            known = {unicodedata.normalize("NFKC", k) for k in self.reverse}
            if any(norm[s:e] not in known for s, e, _ in _find(_fold(norm), self._account_re)):
                raise EgressBlocked("정규화 후 개인정보 형태가 남음 (전각 숫자 등)")
        if self.forward and re.search(_bounded(self.forward), masked):
            raise EgressBlocked("마스킹 후 원값이 남음")

    def unmask(self, text: str, json_string: bool = False) -> str:
        """응답 안의 대체값을 원값으로 되돌린다. 경계(_bounded)를 넘어 이어진 일치는 다른 값의 일부로 보고 바꾸지 않는다.
        json_string=True면 JSON 문서 안에 넣는 것이므로 원값을 JSON 문자열 규칙으로 이스케이프한다."""
        if not self.reverse:
            return text
        if self._reverse_re is None:
            self._reverse_re = re.compile(_bounded(self.reverse))

        def back(m: re.Match) -> str:
            original = self.reverse[m.group()]
            return json.dumps(original, ensure_ascii=False)[1:-1] if json_string else original
        return self._reverse_re.sub(back, text)

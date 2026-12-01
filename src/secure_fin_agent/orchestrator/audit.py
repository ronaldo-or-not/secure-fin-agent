"""감사 로그 봉인 (Day 13). 장애 이력(incident:{id}:history)을 HMAC 체인으로 묶어, 중간 기록을 고치면 검증이 실패하게 한다.

시행세칙 제2조의7 제2호(변경 전후 기록)에 대응하는 이 프로젝트의 해석이다.

구조
- incident:{id}:audit  리스트: 이력 i번째 항목마다 mac_i = HMAC(AUDIT_SECRET, id · i · mac_(i-1) · 이력 원문 문자열)
- 앵커 파일(Redis 밖, 추가만): 봉인할 때마다 (id, 길이, 마지막 mac)을 한 줄씩 남긴다

왜 이렇게 나눴나
- store.py는 뮤테이션 결과에 해시로 고정돼 있어 이력을 쓰는 트랜잭션 안에 체인을 넣을 수 없다. 이력은 store.py만 쓰고,
  봉인은 쓴 뒤에 따로 한다 (하위 클래스로 transition을 다시 구현하면 뮤테이션 테스트한 코드가 실제로 도는 코드가 아니게 된다)
- 해시만 쓰면 Redis에 쓸 수 있는 사람이 항목을 고치고 체인을 다시 계산할 수 있다 → 키가 있어야 계산되는 HMAC.
  키(AUDIT_SECRET)는 Redis에 두지 않고 접수 API와 실행기의 환경에만 둔다
- 앞부분을 통째로 지우고(이력·봉인 둘 다 같은 길이로 자름) 나머지가 맞으면 HMAC만으로는 모른다 → Redis 밖 앵커와 길이를 비교한다

- 봉인은 '누가 썼는지'를 모른다: Redis에 직접 넣은 가짜 승인 이력도 다음 봉인 때 정상으로 봉인됐다 (Day 13 적대적 검토에서 재현,
  반영 200). 그래서 사람의 결정·반영 이력은 접수 API가 쓰는 트랜잭션 안에서 영수증(receipt)을 같이 남기고, 반영 전 full_check가
  체인 + 모든 이력 봉인됨 + 결정마다 영수증을 확인한다. 반영 때는 봉인하지 않고 검증만 한다

한계 (테스트로 고정: tests/test_guardrails.py)
- 쓰기와 봉인 사이: 봉인 전에 고친 워커 이력·결과(diff)는 고친 채로 봉인된다 (실행기는 run_once 직후 봉인하므로 그 사이만).
  결정 이력은 영수증이 있어 해당 없음. 검증 대기 전이의 봉인은 결과 해시를 묶어서, 봉인 뒤 diff를 바꾸면 검증이 실패한다
- 반영 직전에 같은 알림이 다시 와서(심각도 상승 메모) 봉인 전이면 반영이 '봉인 안 된 이력'으로 한 번 거부될 수 있다 (다시 하면 통과)
- 사람의 신원: 결정 이력의 actor는 n8n이 전달한 Mattermost 사용자 id다. n8n이 침해되면 id를 지어낼 수 있다
- 마지막 앵커 뒤의 꼬리: 앵커는 접수 API만 남긴다 (API 컨테이너의 볼륨. 실행기는 호스트 프로세스라 같은 파일을 볼 수 없다).
  실행기가 봉인한 꼬리를 이력·봉인 둘 다 잘라 내면, 다음 API 봉인까지는 알 수 없다
- 키를 가진 프로세스(접수 API, 실행기)를 장악하면 체인을 새로 만들 수 있다. 앵커가 그 이전 부분을 지킨다
- 상태 필드: 지금 상태가 마지막 이력의 다음 상태와 같은지 본다 (이력 없이 state만 바꾼 것). 상태와 이력을 같이 위조하면 위 체인 검사로 간다
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from pathlib import Path

import redis

MIN_SECRET = 32
MAX_WATCH_RETRIES = 50
# 사람의 결정(버튼)과 반영으로만 들어가는 상태. 이 이력 항목은 접수 API가 쓰는 순간 영수증(HMAC)을 같이 남긴다 (app.py move_from)
DECISION_STATES = frozenset({"awaiting_approval", "approved", "rejected", "deployed"})


def _load(entry: str) -> dict | None:
    """이력 한 줄. 형식이 틀리면 None (위조 항목의 타입 혼동으로 500이 나지 않게)."""
    try:
        h = json.loads(entry)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(h, dict) or not all(isinstance(h.get(k), (str, type(None))) for k in ("from", "to", "actor")):
        return None
    return h


def _mac(secret: str, incident_id: str, index: int, prev: str, entry: str) -> str:
    msg = json.dumps([incident_id, index, prev, entry], ensure_ascii=False).encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()



def receipts_key(incident_id: str) -> str:
    """결정 영수증 목록의 키. incident:* 밖에 둔다 (Day 19): Redis ACL에서 실행기 계정은 incident:*에 쓸 수 있지만
    영수증은 읽기만 해야 한다. 같은 접두어 안에서는 ACL 패턴으로 쓰기만 막을 수 없다."""
    return f"receipt:{incident_id}"

class AnchorCorrupt(Exception):
    pass


@dataclass(frozen=True)
class Verdict:
    ok: bool
    entries: int
    sealed: int
    reason: str = ""

    def as_dict(self) -> dict:
        return {"ok": self.ok, "entries": self.entries, "sealed": self.sealed, "reason": self.reason}


class AuditLog:
    def __init__(self, client: redis.Redis, secret: str, anchor: Path | None = None):
        if len(secret or "") < MIN_SECRET:
            raise ValueError(f"AUDIT_SECRET이 없거나 짧음 ({MIN_SECRET}자 이상)")
        self.r, self.secret, self.anchor = client, secret, anchor

    @staticmethod
    def _keys(incident_id: str) -> tuple[str, str]:
        return f"incident:{incident_id}:history", f"incident:{incident_id}:audit"

    def _chain(self, incident_id: str, entries: list[str], result: str | None = None) -> list[str]:
        """result: '검증 대기'로 가는 항목(워커가 결과를 같은 트랜잭션에서 씀)의 봉인에 결과 해시를 묶는다.
        봉인 뒤 Redis에서 diff를 바꾸면 검증자가 가짜 diff를 보고 승인하게 된다 (Day 13 두 번째 검토)."""
        macs, prev = [], ""
        digest = hashlib.sha256((result or "").encode()).hexdigest()
        for i, entry in enumerate(entries):
            h = _load(entry)
            bound = entry + "\n" + digest if h and h.get("to") == "awaiting_verification" and h.get("from") != h.get("to") else entry
            prev = _mac(self.secret, incident_id, i, prev, bound)
            macs.append(prev)
        return macs

    def receipt(self, incident_id: str, entry: str, result: str | None) -> str:
        """결정 이력 항목의 영수증. 접수 API가 그 항목을 쓰는 트랜잭션 안에서 같이 남긴다.

        봉인은 '쓴 뒤에' 하므로, Redis에 직접 넣은 가짜 승인 이력도 다음 봉인 때 정상으로 봉인된다 (Day 13 적대적 검토에서 재현:
        가짜 검증·승인 이력 + state=approved → 반영 200). 결정은 모두 app.py의 move_from 한 곳에서 쓰므로, 거기서 키로 서명한다.
        """
        # 결과(원인·diff·테스트, incident 해시의 result 원문)도 묶는다: 이력만 봉인하면 승인 뒤 diff를 바꿔도 반영됐다 (Day 13 검토 후 확인).
        # 체인은 '누가·언제', 영수증은 '무엇을' 승인했는지까지 지킨다. payload(알림)는 심각도 상승으로 정상적으로 바뀌므로 넣지 않는다
        digest = hashlib.sha256((result or "").encode()).hexdigest()
        msg = json.dumps(["decision", incident_id, entry, digest], ensure_ascii=False).encode()
        return hmac.new(self.secret.encode(), msg, hashlib.sha256).hexdigest()

    def decisions(self, incident_id: str) -> tuple[Verdict, set[str], set[str]]:
        """결정 경로 검사 → (판정, 검증자, 승인자). 검증자·승인자는 영수증이 있는 전이에서만 뽑는다.

        두 번째 검토에서 재현: from = to인 가짜 '메모'(예: approved → approved)는 영수증 검사를 건너뛰는데 store.actors는 to만 보고
        검증자·승인자로 셌다 → Redis에 만든 가짜 장애가 반영 200. 그래서
        - 첫 이력은 접수(None → received, intake)여야 한다
        - 결정 상태(검증 이후)로 가는 from = to 항목은 정상 흐름에 없다 → 거부
        - 결정 전이마다 영수증, 검증자·승인자는 영수증 있는 전이에서만
        """
        entries = self.r.lrange(f"incident:{incident_id}:history", 0, -1)
        receipts = set(self.r.lrange(receipts_key(incident_id), 0, -1))
        result = self.r.hget(f"incident:{incident_id}", "result")
        verifiers: set[str] = set()
        approvers: set[str] = set()

        def bad(reason: str) -> tuple[Verdict, set[str], set[str]]:
            return Verdict(False, len(entries), -1, reason), set(), set()

        first = _load(entries[0]) if entries else None
        if not first or first.get("from") is not None or first.get("to") != "received" or first.get("actor") != "intake":
            return bad("첫 이력이 접수(intake)가 아님")
        for i, entry in enumerate(entries):
            h = _load(entry)
            if h is None:
                return bad(f"{i}번째 이력 형식 오류")
            to = h.get("to")
            if to not in DECISION_STATES:
                continue
            if h.get("from") == to:
                return bad(f"{i}번째 이력: {to} 상태의 메모는 접수 API가 쓰지 않음 (위조)")
            if self.receipt(incident_id, entry, result) not in receipts:
                return bad(f"{i}번째 이력({to})에 맞는 접수 API 영수증이 없음 (API를 거치지 않은 결정, 또는 승인 뒤 결과가 바뀜)")
            if (h.get("from"), to) == ("awaiting_verification", "awaiting_approval"):
                verifiers.add(h["actor"])
            elif (h.get("from"), to) == ("awaiting_approval", "approved"):
                approvers.add(h["actor"])
        return Verdict(True, len(entries), -1), verifiers, approvers

    def full_check(self, incident_id: str, for_deploy: bool = False) -> Verdict:
        """체인·앵커·상태(verify) + 모든 이력이 봉인됨 + 결정 경로. 반영 때는 앵커와 서로 다른 검증자·승인자까지 요구한다."""
        v = self.verify(incident_id)
        if v.ok and v.sealed != v.entries:
            return Verdict(False, v.entries, v.sealed, f"봉인 안 된 이력 {v.entries - v.sealed}개")
        if not v.ok:
            return v
        d, verifiers, approvers = self.decisions(incident_id)
        if not d.ok:
            return Verdict(False, v.entries, v.sealed, d.reason)
        if for_deploy:
            if self.anchor is not None and self._anchored(incident_id) is None:   # API를 거쳐 접수된 장애는 앵커가 있다
                return Verdict(False, v.entries, v.sealed, "앵커 기록 없음 (접수 API를 거치지 않은 장애)")
            if not verifiers or not approvers or verifiers & approvers:
                return Verdict(False, v.entries, v.sealed, "영수증 있는 이력상 검증자와 승인자가 따로 있지 않음")
        return v

    def _anchored(self, incident_id: str) -> tuple[int, str] | None:
        """앵커 파일에서 이 장애의 마지막 (길이, mac)."""
        if self.anchor is None or not self.anchor.exists():
            return None
        last = None
        with self.anchor.open(encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    raise AnchorCorrupt(f"앵커 파일 손상 ({self.anchor.name})") from None
                if rec["id"] == incident_id:
                    last = (rec["n"], rec["mac"])
        return last

    def verify(self, incident_id: str) -> Verdict:
        hkey, akey = self._keys(incident_id)
        # 이력·봉인·상태를 한 번에 읽는다 (MULTI): 따로 읽으면 그 사이 전이가 끼어 '상태 ≠ 마지막 이력'으로 잘못 판정한다
        with self.r.pipeline(transaction=True) as snap:
            snap.lrange(hkey, 0, -1)
            snap.lrange(akey, 0, -1)
            snap.hget(f"incident:{incident_id}", "state")
            snap.hget(f"incident:{incident_id}", "result")
            entries, macs, state, result = snap.execute()
        n, sealed = len(entries), len(macs)
        if sealed > n:
            return Verdict(False, n, sealed, "봉인이 이력보다 많음 (이력이 지워짐)")
        parsed = [_load(e) for e in entries]
        if any(h is None for h in parsed):
            return Verdict(False, n, sealed, "이력 형식 오류 (JSON 객체가 아님)")
        expected = self._chain(incident_id, entries[:sealed], result)
        for i, (got, want) in enumerate(zip(macs, expected, strict=True)):
            if not hmac.compare_digest(got, want):
                return Verdict(False, n, sealed, f"{i}번째 이력이 봉인과 맞지 않음 (고쳐졌거나 순서가 바뀜)")
        # 이력을 거치지 않고 상태만 바꾼 경우 (예: Redis에서 직접 state=deployed): 이력은 그대로라 체인은 맞는다
        # 상태가 실제로 바뀐 항목(from ≠ to)만 본다: store.note()는 상태를 읽고 쓰는 두 단계라, 그 사이 전이가 끼면 낡은 상태의
        # 메모가 마지막에 남는다 (검토 지적). 메모(from = to)까지 보면 그때부터 영구히 '불일치'가 된다
        changes = [h for h in parsed if h.get("to") and h.get("from") != h.get("to")]
        last = changes[-1]["to"] if changes else None
        if state is not None and last is not None and state != last:
            return Verdict(False, n, sealed, f"지금 상태({state})가 마지막 이력({last})과 다름 (이력 없이 상태 변경)")
        try:
            anchored = self._anchored(incident_id)
        except AnchorCorrupt as e:   # 반영은 막고(실패로), 원인은 구분해서 알린다 (500이 아니라)
            return Verdict(False, n, sealed, str(e))
        if anchored is not None:
            an, amac = anchored
            if sealed < an:
                return Verdict(False, n, sealed, f"봉인이 앵커({an}개)보다 짧음 (뒷부분이 지워짐)")
            if not hmac.compare_digest(macs[an - 1], amac):
                return Verdict(False, n, sealed, f"앵커의 {an}번째 봉인과 다름")
        return Verdict(True, n, sealed)

    def seal(self, incident_id: str) -> Verdict:
        """아직 봉인 안 된 이력 항목을 봉인한다. 이미 봉인된 부분이 깨져 있으면 봉인하지 않고 실패를 돌려준다."""
        hkey, akey = self._keys(incident_id)
        with self.r.pipeline() as pipe:
            for _ in range(MAX_WATCH_RETRIES):
                try:
                    pipe.watch(hkey, akey)
                    verdict = self.verify(incident_id)
                    if not verdict.ok:
                        pipe.reset()
                        return verdict
                    entries = pipe.lrange(hkey, 0, -1)
                    if verdict.sealed == len(entries):
                        pipe.reset()
                        self._write_anchor(incident_id, len(entries), self.r.lrange(akey, -1, -1))
                        return verdict
                    macs = self._chain(incident_id, entries, pipe.hget(f"incident:{incident_id}", "result"))
                    pipe.multi()
                    pipe.rpush(akey, *macs[verdict.sealed:])
                    pipe.execute()
                    self._write_anchor(incident_id, len(entries), macs[-1:])
                    return Verdict(True, len(entries), len(entries))
                except redis.WatchError:
                    continue
        raise RuntimeError(f"감사 봉인 경합이 {MAX_WATCH_RETRIES}회 반복됨 ({incident_id})")

    def _write_anchor(self, incident_id: str, n: int, last: list[str]) -> None:
        if self.anchor is None or not n or not last:
            return
        prev = self._anchored(incident_id)
        if prev is not None and prev[0] == n:
            return
        line = json.dumps({"id": incident_id, "n": n, "mac": last[0]}) + "\n"
        fd = os.open(self.anchor, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)

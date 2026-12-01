"""[서버] Day 19: Redis 계정 분리(ACL)를 실제 Redis에서 확인하고 기록한다.

    uv run python scripts/acl_check.py        # 파이프라인(pipeline-up) 실행 중, 프록시 127.0.0.1:11530

비밀번호는 .env.pipeline에서 읽는다 (명령줄·화면에 내지 않음). 시험 키는 acltest 접두어의 장애 id로 만들고 끝에 지운다.
기록: data/pipeline/day19/acl-<시각>.json (기대와 실제가 모두 같으면 all_pass)
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import redis

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from secure_fin_agent.orchestrator.audit import AuditLog, receipts_key

PORT = int(os.environ.get("SFA_REDIS_PORT", "11530"))
IID = "ac1e57000001"      # 시험용 장애 id (12자리 16진)


def env() -> dict[str, str]:
    return dict(ln.split("=", 1) for ln in (ROOT / ".env.pipeline").read_text().splitlines() if "=" in ln)


def client(user: str | None, password: str | None) -> redis.Redis:
    return redis.Redis(host="127.0.0.1", port=PORT, username=user, password=password, decode_responses=True)


def attempt(fn) -> str:
    try:
        fn()
        return "allowed"
    except redis.exceptions.NoPermissionError:
        return "denied"
    except redis.exceptions.AuthenticationError:
        return "auth_failed"
    except redis.exceptions.ResponseError as e:
        return "denied" if "NOPERM" in str(e) or "NOAUTH" in str(e) else f"error: {str(e)[:80]}"


def main() -> int:
    e = env()
    ops = client("ops", e["REDIS_PASSWORD"])
    api = client("api", e["REDIS_API_PASSWORD"])
    runner = client("runner", e["REDIS_RUNNER_PASSWORD"])
    deployer = client("deployer", e["REDIS_DEPLOYER_PASSWORD"])
    key, hist = f"incident:{IID}", f"incident:{IID}:history"
    ops.delete(key, hist, f"incident:{IID}:audit", receipts_key(IID))
    ops.hset(key, mapping={"state": "awaiting_approval", "payload": "{}", "created_at": "x", "attempts": 0, "duplicates": 0})
    ops.rpush(hist, json.dumps({"at": "x", "from": None, "to": "received", "actor": "intake", "note": ""}))

    checks = [  # (설명, 계정, 동작, 기대)
        # 기본 계정이 꺼져 있으면 Redis는 NOAUTH(인증 필요)로 거부한다 → redis-py는 인증 오류로 올린다.
        # 첫 기록(acl-20261201-182832)은 기대값을 'denied'로 잘못 적어 FAIL로 나왔다 (거부된 것은 같음)
        ("기본 계정(비밀번호 없음) 접속", "default", lambda: client(None, None).ping(), "auth_failed"),
        ("옛 단일 비밀번호로 기본 계정 접속", "default", lambda: client(None, e["REDIS_PASSWORD"]).ping(), "auth_failed"),
        ("실행기: 장애 상태 쓰기", "runner", lambda: runner.hset(key, "attempts", 1), "allowed"),
        ("실행기: 이력 쓰기", "runner", lambda: runner.rpush(hist, json.dumps({"at": "x", "from": "analyzing", "to": "analyzing",
                                                                         "actor": "w", "note": "acl"})), "allowed"),
        ("실행기: 영수증 읽기", "runner", lambda: runner.lrange(receipts_key(IID), 0, -1), "allowed"),
        ("실행기: 영수증 쓰기 (결정 위조)", "runner", lambda: runner.rpush(receipts_key(IID), "forged"), "denied"),
        ("실행기: 중복 제거 키 쓰기", "runner", lambda: runner.set("dedupe:acltest", "x"), "denied"),
        ("실행기: 전체 삭제", "runner", lambda: runner.flushall(), "denied"),
        ("실행기: 스크립트 실행 (EVAL)", "runner", lambda: runner.eval("return 1", 0), "denied"),
        ("배포 담당: 장애 읽기", "deployer", lambda: deployer.hget(key, "state"), "allowed"),
        ("배포 담당: 장애 목록 (SCAN)", "deployer", lambda: list(deployer.scan_iter("incident:*", count=100)), "allowed"),
        ("배포 담당: 상태 쓰기", "deployer", lambda: deployer.hset(key, "state", "approved"), "denied"),
        ("배포 담당: 영수증 읽기", "deployer", lambda: deployer.lrange(receipts_key(IID), 0, -1), "denied"),
        ("접수 API: 영수증 쓰기", "api", lambda: api.rpush(receipts_key(IID), "x"), "allowed"),
        ("접수 API: 설정 읽기 (CONFIG)", "api", lambda: api.config_get("maxmemory"), "denied"),
        ("접수 API: 전체 삭제", "api", lambda: api.flushall(), "denied"),
    ]
    rows = []
    for desc, user, fn, want in checks:
        got = attempt(fn)
        rows.append({"check": desc, "user": user, "expected": want, "actual": got, "pass": got == want})
        print(("OK  " if got == want else "FAIL"), f"{desc}: {got} (기대 {want})")
    ops.delete(receipts_key(IID), "dedupe:acltest")

    # 끝까지: 실행기 계정으로 승인 이력을 위조하면, 감사 검사는 영수증이 없어 반영을 거부해야 한다
    audit = AuditLog(ops, e["AUDIT_SECRET"])
    runner.hset(key, "state", "approved")
    for frm, to, actor in (("awaiting_verification", "awaiting_approval", "mattermost:v"),
                           ("awaiting_approval", "approved", "mattermost:a")):
        runner.rpush(hist, json.dumps({"at": "x", "from": frm, "to": to, "actor": actor, "note": "위조"}))
    audit.seal(IID)   # 실행기는 봉인 키를 가진다 (Day 13) → 체인까지 맞춘 위조. 남는 차이는 영수증뿐이어야 한다
    verdict = audit.full_check(IID)
    forged = {"check": "실행기 계정으로 승인 이력 위조 + 봉인 → 감사 검사", "expected": "rejected (영수증 없음)",
              "actual": "rejected" if not verdict.ok else "accepted", "reason": verdict.reason}
    forged["pass"] = not verdict.ok and "영수증" in verdict.reason
    rows.append(forged)
    print(("OK  " if forged["pass"] else "FAIL"), forged["check"], verdict.reason)
    ops.delete(key, hist, f"incident:{IID}:audit", receipts_key(IID))

    record = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "redis_version": ops.info("server")["redis_version"],
              "checks": rows, "all_pass": all(r["pass"] for r in rows)}
    out = ROOT / "data" / "pipeline" / "day19" / f"acl-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("기록:", out.relative_to(ROOT), "all_pass", record["all_pass"])
    return 0 if record["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

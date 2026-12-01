#!/usr/bin/env python3
"""[서버] Day 12 완료 기준 확인: 알림 100번 → Agent 호출 1번, 메신저 버튼 클릭이 장애 상태를 바꾼다.

    python3 scripts/pipeline_demo.py alerts --count 100 --concurrency 1     # n8n 접수 웹훅으로 같은 알림 100번
    python3 scripts/pipeline_demo.py alerts --count 100 --concurrency 20    # 동시에 (알림 폭주)
    (실행기: uv run python -m secure_fin_agent.orchestrator.runner --once)
    python3 scripts/pipeline_demo.py click <장애 id> [--reject]              # verifier1 검증 → approver1 승인 (버튼 API)
    python3 scripts/pipeline_demo.py settle data/pipeline/day12-alerts-*.json   # Agent 호출 수 집계 → day12-summary

결과는 data/pipeline/day12-*.json에 남긴다 (문서 숫자는 이 파일에서 옮긴다). 비밀값은 .env.pipeline에서 읽고 출력하지 않는다.
버튼 클릭: 브라우저가 버튼을 누를 때 부르는 Mattermost API(POST /api/v4/posts/{post}/actions/{action})를 사람 계정으로 부른다.
장애 상태는 Redis(프록시 11530)에서 직접 읽는다 (접수 API는 호스트 포트가 없다).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import string
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
OUT = ROOT / "data" / "pipeline" / os.environ.get("SFA_PIPELINE_SUBDIR", "")   # 검토 후 재확인은 하위 폴더로
N8N = "http://127.0.0.1:11510/webhook"
MM = "http://127.0.0.1:11520/api/v4"


def env() -> dict[str, str]:
    return dict(line.split("=", 1) for line in (ROOT / ".env.pipeline").read_text().splitlines() if "=" in line)


def call(method: str, url: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict | list | None, dict]:
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None), dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), dict(e.headers)
        except json.JSONDecodeError:
            return e.code, {"raw": raw[:200].decode(errors="replace")}, dict(e.headers)


def store():
    import redis

    from secure_fin_agent.orchestrator.store import IncidentStore
    # Day 19: 운영자 계정(ops). 가드레일 시연은 Redis를 직접 고쳐 위조를 재현하므로 모든 키 권한이 필요하다
    return IncidentStore(redis.Redis(host="127.0.0.1", port=11530, username="ops", password=env()["REDIS_PASSWORD"],
                                     decode_responses=True))


def provenance() -> dict:
    import subprocess
    def git(*a: str) -> str:
        return subprocess.run(["git", *a], check=False, cwd=ROOT, capture_output=True, text=True).stdout.strip()
    return {"git_commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain", "--", "src", "n8n",
                                                                       "scripts", "docker"))}


def save(kind: str, record: dict, day: str = "day12") -> Path:
    record["provenance"] = provenance()
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{day}-{kind}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def alerts(count: int, concurrency: int, scenario: str) -> None:
    token = env()["ALERT_WEBHOOK_TOKEN"]
    # 실행마다 다른 장애가 되도록 글자 꼬리표 (숫자는 지문에서 지워지므로 글자로)
    tag = "".join(random.choices(string.ascii_lowercase, k=6))
    alert = {"service": "fin-service", "error_type": "PrivacyLeak", "endpoint": "POST /notifications",
             "severity": "critical", "details": {"scenario": scenario}}

    def send(i: int) -> dict:
        body = {**alert, "trace_id": f"{tag}-{i}",
                "message": f"[개인정보 점검 {tag}] 알림 메시지에 14자리 계좌번호가 가려지지 않음 ({i + 1}번째 탐지)"}
        t = time.perf_counter()
        status, resp, _ = call("POST", f"{N8N}/alert", body, {"X-SFA-Token": token})
        return {"i": i, "status": status, "seconds": round(time.perf_counter() - t, 3), "response": resp}

    started = time.time()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(send, range(count)))
    forwarded = [r for r in results if isinstance(r["response"], dict) and r["response"].get("forwarded")]
    api = [r["response"].get("api") or {} for r in forwarded]
    ids = sorted({a["id"] for a in api if a.get("id")})
    s = store()
    incidents = {i: s.get(i) for i in ids}
    unauth = call("POST", f"{N8N}/alert", {**alert, "message": "인증 없는 요청"})[0]
    record = {"kind": "alerts", "tag": tag, "count": count, "concurrency": concurrency, "scenario": scenario,
              "seconds": round(time.time() - started, 2),
              "http_status": {str(k): sum(1 for r in results if r["status"] == k) for k in {r["status"] for r in results}},
              "n8n_forwarded": len(forwarded), "n8n_dropped": count - len(forwarded),
              "drop_reasons": sorted({r["response"].get("reason") for r in results
                                      if isinstance(r["response"], dict) and not r["response"].get("forwarded")} - {None}),
              "api_created": sum(1 for a in api if a.get("duplicate") is False),
              "api_duplicate": sum(1 for a in api if a.get("duplicate") is True),
              "incident_ids": ids,
              "incidents": {i: {"state": v["state"], "duplicates": v["duplicates"]} for i, v in incidents.items() if v},
              "unauthenticated_status": unauth, "results": results}
    path = save("alerts", record)
    print(json.dumps({k: record[k] for k in ("count", "concurrency", "http_status", "n8n_forwarded", "api_created",
                                              "api_duplicate", "incident_ids", "incidents", "unauthenticated_status")},
                     ensure_ascii=False))
    print("기록:", path.relative_to(ROOT))


def login(username: str, password: str) -> str:
    status, _, hdr = call("POST", f"{MM}/users/login", {"login_id": username, "password": password})
    if status != 200:
        sys.exit(f"{username} 로그인 실패 ({status})")
    return hdr.get("Token") or hdr.get("token")


def find_post(token: str, channel_id: str, incident_id: str) -> dict:
    _, posts, _ = call("GET", f"{MM}/channels/{channel_id}/posts?per_page=50", headers={"Authorization": f"Bearer {token}"})
    for pid in posts["order"]:
        if f"[장애 {incident_id}]" in posts["posts"][pid]["message"]:
            return posts["posts"][pid]
    sys.exit(f"장애 {incident_id}의 메시지를 찾지 못함")


def show(incident_id: str) -> None:
    """기록 없이 메시지만 본다 (버튼은 누르지 않음)."""
    e = env()
    post = find_post(login("verifier1", e["MM_VERIFIER_PASSWORD"]), e["MM_CHANNEL_ID"], incident_id)
    print(post["message"])
    print(json.dumps(post.get("props"), ensure_ascii=False))


def click(incident_id: str, reject: bool = False) -> None:
    e = env()
    s = store()
    verifier = login("verifier1", e["MM_VERIFIER_PASSWORD"])
    approver = login("approver1", e["MM_APPROVER_PASSWORD"])
    steps = []

    def press(who: str, token: str, action: str) -> dict:
        post = find_post(token, e["MM_CHANNEL_ID"], incident_id)
        actions = [a for att in (post.get("props") or {}).get("attachments", []) for a in att.get("actions", [])]
        visible = {"action_ids": [a.get("id") for a in actions],
                   # 사람 화면으로 오는 버튼에 콜백 주소·토큰(context)이 보이는지
                   "client_sees_integration": any("integration" in a for a in actions),
                   "client_sees_token": any(json.dumps(a).find('"token"') >= 0 for a in actions)}
        before = str(s.state(incident_id))
        status, resp, _ = call("POST", f"{MM}/posts/{post['id']}/actions/{action}", {},
                               {"Authorization": f"Bearer {token}"})
        time.sleep(1)
        step = {"who": who, "action": action, "state_before": before, "mattermost_status": status,
                "response": resp, "state_after": str(s.state(incident_id)), **visible}
        steps.append(step)
        print(json.dumps({k: v for k, v in step.items() if k != "response"}, ensure_ascii=False))
        return step

    if reject:
        press("verifier1", verifier, "reject")
    else:
        press("verifier1", verifier, "verify")
        press("verifier1", verifier, "approve")      # 검증자가 승인 → 거부되어야 함 (상태 그대로)
        press("approver1", approver, "approve")
    incident = s.get(incident_id)
    final_post = find_post(verifier, e["MM_CHANNEL_ID"], incident_id)
    record = {"kind": "click", "incident_id": incident_id, "steps": steps, "final_state": incident["state"],
              "final_message": final_post["message"], "final_props": final_post.get("props"),
              "agent_result": incident["result"],
              "history": incident["history"]}
    print("기록:", save("click", record).relative_to(ROOT))


def settle(paths: list[str]) -> None:
    """알림 실행 기록들 + 장애 이력 → 요약 (Agent 호출 = 이력의 '분석 중' 전이 수). 문서 표는 이 파일에서 만든다."""
    s = store()
    runs = []
    for path in paths:
        rec = json.loads(Path(path).read_text(encoding="utf-8"))
        histories = {i: s.get(i)["history"] for i in rec["incident_ids"]}
        runs.append({"file": Path(path).name, "count": rec["count"], "concurrency": rec["concurrency"],
                     "n8n_forwarded": rec["n8n_forwarded"], "api_created": rec["api_created"],
                     "api_duplicate": rec["api_duplicate"], "incidents": len(rec["incident_ids"]),
                     "agent_calls": sum(1 for h in histories.values() for x in h if x["to"] == "analyzing"),
                     "final_states": sorted(s.get(i)["state"] for i in rec["incident_ids"]),
                     "unauthenticated_status": rec["unauthenticated_status"]})
    print(json.dumps(runs, ensure_ascii=False, indent=1))
    print("기록:", save("summary", {"kind": "summary", "runs": runs}).relative_to(ROOT))


def redeploy(target: str) -> None:
    """라우팅 규칙 변경 비교(ADR-005): 바꾼 규칙을 반영하는 명령과 걸린 시간을 잰다. 서비스가 다시 응답할 때까지.

    n8n: 흐름 가져오기·활성화(pipeline_setup.py) → n8n 재시작 → 접수 웹훅 응답
    api: 이미지 빌드 → 컨테이너 재생성 → 접수 API 응답 (n8n 접수 흐름을 거쳐 확인)
    """
    import subprocess
    compose = ["docker", "compose", "-f", "docker/compose.pipeline.yaml", "--env-file", ".env.pipeline"]
    cmds = {"n8n": [["python3", "scripts/pipeline_setup.py"], ["docker", "restart", "sfa-pipeline-n8n-1"]],
            "api": [[*compose, "build", "api"], [*compose, "up", "-d", "api"]]}[target]
    token = env()["ALERT_WEBHOOK_TOKEN"]
    probe = {"service": "probe", "error_type": "Probe", "endpoint": "GET /", "message": "재배포 확인", "severity": "low"}
    steps, t0 = [], time.perf_counter()
    for cmd in cmds:
        t = time.perf_counter()
        rc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False).returncode
        steps.append({"cmd": " ".join(cmd[-3:]), "rc": rc, "seconds": round(time.perf_counter() - t, 1)})
    # 규칙을 되돌리는 변경으로 잰다 (빌드 캐시가 같은 내용을 재사용하지 않도록 실제 내용이 바뀐 반영)
    # n8n: 접수 웹훅이 응답하면 됨 (low 알림은 n8n 필터에서 끝난다)
    # api: low 알림은 API까지 가지 않는다 → 컨테이너 안에서 /health에 HTTP 응답(토큰 없으면 401)이 오는지 본다
    #      (처음 기록 day12-redeploy-api-20261130-002945.json은 n8n 응답만 보고 API를 확인하지 않았다)
    api_probe = ["docker", "exec", "sfa-pipeline-api-1", "python", "-c",
                 ("import urllib.request,urllib.error\ntry: urllib.request.urlopen('http://127.0.0.1:8000/health')\n"
                  "except urllib.error.HTTPError: pass")]
    t = time.perf_counter()
    while time.perf_counter() - t < 300:
        try:
            if target == "n8n" and call("POST", f"{N8N}/alert", probe, {"X-SFA-Token": token})[0] == 200:
                break
            if target == "api" and subprocess.run(api_probe, capture_output=True, check=False).returncode == 0:
                break
        except OSError:
            pass
        time.sleep(0.2)
    steps.append({"cmd": "응답 대기", "seconds": round(time.perf_counter() - t, 1)})
    record = {"kind": "redeploy", "target": target, "steps": steps, "total_seconds": round(time.perf_counter() - t0, 1)}
    print(json.dumps(record, ensure_ascii=False))
    print("기록:", save(f"redeploy-{target}", record).relative_to(ROOT))


# 접수 API는 호스트 포트가 없다 → 컨테이너 안에서 부른다. 토큰은 컨테이너 환경 변수에서 읽는다 (명령줄에 비밀값 없음)
API_IN_CONTAINER = """
import json, os, sys, urllib.request, urllib.error
method, path, mode = sys.argv[1:4]
h = {"Authorization": "Bearer " + os.environ["API_TOKEN"], "Content-Type": "application/json"}
if mode == "deploy":
    h["X-Deploy-Token"] = os.environ["DEPLOY_TOKEN"]
elif mode == "api-as-deploy":
    h["X-Deploy-Token"] = os.environ["API_TOKEN"]
body = json.dumps({"actor": "release-mgr", "note": "Day 13 시연"}).encode() if method == "POST" else None
req = urllib.request.Request("http://127.0.0.1:8000" + path, data=body, method=method, headers=h)
try:
    with urllib.request.urlopen(req) as r:
        print(json.dumps({"status": r.status, "body": json.loads(r.read())}))
except urllib.error.HTTPError as e:
    print(json.dumps({"status": e.code, "body": json.loads(e.read() or b"null")}))
"""


def api_call(method: str, path: str, mode: str = "api") -> dict:
    import subprocess
    out = subprocess.run(["docker", "exec", "sfa-pipeline-api-1", "python", "-c", API_IN_CONTAINER, method, path, mode],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def guardrails(incident_id: str) -> None:
    """[Day 13] 승인된 장애로 서버에서 확인: 배포 토큰 없는 반영 거부, 감사 로그 변조 시 반영 거부, 복구 후 반영.

    변조는 시연 장애의 이력 한 줄(승인 기록의 actor)을 바꿨다가 원문 그대로 되돌린다.
    """
    s = store()
    assert s.state(incident_id).value == "approved", "승인된 장애로만 시연"
    hkey = f"incident:{incident_id}:history"
    steps = []

    def step(name: str, res: dict, expect: int | bool) -> None:
        got = res.get("status") if isinstance(expect, int) and not isinstance(expect, bool) else res["body"].get("ok")
        steps.append({"step": name, "status": res.get("status"), "body": res["body"], "expected": expect, "pass": got == expect})
        print(name, res.get("status"), json.dumps(res["body"], ensure_ascii=False)[:160])

    step("감사 로그 검증 (변조 전)", api_call("GET", f"/incidents/{incident_id}/audit"), True)
    step("반영: API 토큰만", api_call("POST", f"/incidents/{incident_id}/deploy", "api"), 403)
    step("반영: API 토큰을 배포 토큰 자리에", api_call("POST", f"/incidents/{incident_id}/deploy", "api-as-deploy"), 403)
    idx = next(i for i, h in enumerate(s.r.lrange(hkey, 0, -1)) if json.loads(h).get("to") == "approved")
    original = s.r.lindex(hkey, idx)
    forged = json.loads(original)
    forged["actor"] = "mattermost:" + "z" * 26
    s.r.lset(hkey, idx, json.dumps(forged, ensure_ascii=False))
    try:
        step(f"이력 {idx}번째(승인자) 변조 후 감사 로그 검증", api_call("GET", f"/incidents/{incident_id}/audit"), False)
        step("변조 상태에서 반영 (배포 토큰 있음)", api_call("POST", f"/incidents/{incident_id}/deploy", "deploy"), 409)
    finally:
        s.r.lset(hkey, idx, original)
    step("원문 복구 후 감사 로그 검증", api_call("GET", f"/incidents/{incident_id}/audit"), True)
    step("반영 (배포 토큰)", api_call("POST", f"/incidents/{incident_id}/deploy", "deploy"), 200)
    step("감사 로그 검증 (반영 후)", api_call("GET", f"/incidents/{incident_id}/audit"), True)
    final = s.get(incident_id)
    record = {"kind": "guardrails", "incident_id": incident_id, "steps": steps, "all_pass": all(x["pass"] for x in steps),
              "final_state": final["state"], "history": [{k: h.get(k) for k in ("from", "to", "actor", "note")}
                                                         for h in final["history"]]}
    print("기록:", save("guardrails", record, day="day13").relative_to(ROOT), "all_pass", record["all_pass"])


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("alerts")
    a.add_argument("--count", type=int, default=100)
    a.add_argument("--concurrency", type=int, default=1)
    a.add_argument("--scenario", default="pilot")
    c = sub.add_parser("click")
    c.add_argument("incident_id")
    c.add_argument("--reject", action="store_true")
    st = sub.add_parser("settle")
    st.add_argument("paths", nargs="+")
    rd = sub.add_parser("redeploy")
    rd.add_argument("target", choices=["n8n", "api"])
    g = sub.add_parser("guardrails")
    g.add_argument("incident_id")
    sh = sub.add_parser("show")
    sh.add_argument("incident_id")
    args = p.parse_args()
    if args.cmd == "alerts":
        alerts(args.count, args.concurrency, args.scenario)
    elif args.cmd == "settle":
        settle(args.paths)
    elif args.cmd == "redeploy":
        redeploy(args.target)
    elif args.cmd == "guardrails":
        guardrails(args.incident_id)
    elif args.cmd == "show":
        show(args.incident_id)
    else:
        click(args.incident_id, args.reject)


if __name__ == "__main__":
    main()

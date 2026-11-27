#!/usr/bin/env python3
"""[서버] 파이프라인 초기 설정 (한 번, 다시 돌려도 이미 있는 것은 건너뜀). 비밀값은 화면에 출력하지 않는다.

1. Mattermost: 관리자(첫 사용자) → 팀 fin-ops → 채널 incidents → 봇 sfa-agent와 토큰
2. n8n: 소유자 계정 → 봇 토큰을 자격 증명(암호화 저장)으로 → n8n/workflows/*.json 가져오기·활성화

봇 토큰·채널 ID는 .env.pipeline에 추가한다 (권한 600). 흐름 파일(git)에는 자격 증명 참조만 남는다.

    python3 scripts/pipeline_setup.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env.pipeline"
MM = "http://127.0.0.1:11520/api/v4"
N8N = "http://127.0.0.1:11510"
N8N_CONTAINER = "sfa-pipeline-n8n-1"
ADMIN_EMAIL = "admin@fin-service.invalid"   # 실제 개인 메일을 쓰지 않는다
N8N_OWNER_EMAIL = "owner@fin-service.invalid"


def load_env() -> dict[str, str]:
    return dict(line.split("=", 1) for line in ENV_FILE.read_text().splitlines() if "=" in line)


def save_env(key: str, value: str) -> None:
    env = load_env()
    if env.get(key) == value:
        return
    lines = [ln for ln in ENV_FILE.read_text().splitlines() if not ln.startswith(f"{key}=")]
    # 임시 파일에 쓰고 바꿔 넣는다: 쓰는 도중 끊기면 N8N_ENCRYPTION_KEY까지 날아가 자격 증명을 복구할 수 없다 (검토 지적)
    tmp = ENV_FILE.with_name(ENV_FILE.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join([*lines, f"{key}={value}"]) + "\n")
    os.replace(tmp, ENV_FILE)


def call(method: str, url: str, body: dict | None = None, token: str | None = None,
         headers: dict | None = None) -> tuple[int, dict | list | None, dict]:
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None), dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), dict(e.headers)
        except json.JSONDecodeError:
            return e.code, {"raw": raw[:200].decode(errors="replace")}, dict(e.headers)


def mattermost(env: dict) -> tuple[str, str]:
    status, _, _ = call("POST", f"{MM}/users", {"email": ADMIN_EMAIL, "username": "sfa-admin",
                                                "password": env["MM_ADMIN_PASSWORD"]})
    print(f"Mattermost 관리자: {'생성' if status == 201 else '이미 있음/건너뜀'} ({status})")
    status, _, hdr = call("POST", f"{MM}/users/login", {"login_id": "sfa-admin", "password": env["MM_ADMIN_PASSWORD"]})
    if status != 200:
        sys.exit(f"Mattermost 로그인 실패 ({status})")
    token = hdr.get("Token") or hdr.get("token")

    status, team, _ = call("GET", f"{MM}/teams/name/fin-ops", token=token)
    if status != 200:
        status, team, _ = call("POST", f"{MM}/teams", {"name": "fin-ops", "display_name": "금융 운영", "type": "I"},
                               token=token)
    print(f"팀 fin-ops: {team['id'][:6]}…")
    status, channel, _ = call("GET", f"{MM}/teams/{team['id']}/channels/name/incidents", token=token)
    if status != 200:
        status, channel, _ = call("POST", f"{MM}/channels", {"team_id": team["id"], "name": "incidents",
                                                              "display_name": "장애 대응", "type": "O"}, token=token)
    print(f"채널 incidents: {channel['id'][:6]}…")

    status, bot, _ = call("GET", f"{MM}/users/username/sfa-agent", token=token)
    if status != 200:
        status, bot, _ = call("POST", f"{MM}/bots", {"username": "sfa-agent", "display_name": "장애 대응 Agent",
                                                      "description": "secure-fin-agent 파이프라인"}, token=token)
        bot = {"id": bot["user_id"]}
    call("POST", f"{MM}/teams/{team['id']}/members", {"team_id": team["id"], "user_id": bot["id"]}, token=token)
    call("POST", f"{MM}/channels/{channel['id']}/members", {"user_id": bot["id"]}, token=token)
    if not load_env().get("MM_BOT_TOKEN"):
        status, tok, _ = call("POST", f"{MM}/users/{bot['id']}/tokens", {"description": "n8n"}, token=token)
        if status != 200:
            sys.exit(f"봇 토큰 생성 실패 ({status}): {tok}")
        save_env("MM_BOT_TOKEN", tok["token"])
    save_env("MM_CHANNEL_ID", channel["id"])
    print("봇 sfa-agent: 팀·채널 가입, 토큰 저장 (.env.pipeline)")
    return channel["id"], load_env()["MM_BOT_TOKEN"]


def copy_in(src: str, dest: str) -> None:
    """파일을 컨테이너에 넣고 소유자를 n8n 사용자(node)로 바꾼다. 권한(600)은 그대로 둔다 (토큰이 들어 있으므로 공개하지 않음)."""
    subprocess.run(["docker", "cp", src, f"{N8N_CONTAINER}:{dest}"], check=True, capture_output=True)
    subprocess.run(["docker", "exec", "-u", "root", N8N_CONTAINER, "chown", "node:node", dest], check=True,
                   capture_output=True)


def n8n_exec(*args: str) -> str:
    out = subprocess.run(["docker", "exec", N8N_CONTAINER, "n8n", *args], check=False, capture_output=True, text=True)
    return (out.stdout + out.stderr).strip()


def n8n(env: dict, channel_id: str, bot_token: str) -> None:
    status, _, _ = call("POST", f"{N8N}/rest/owner/setup", {"email": N8N_OWNER_EMAIL, "firstName": "SFA",
                                                               "lastName": "Owner", "password": env["N8N_OWNER_PASSWORD"]})
    print(f"n8n 소유자: {'생성' if status == 200 else '이미 있음'} ({status})")
    if status != 200:
        # 다른 사용자가 첫 계정을 먼저 만들었을 수 있다 (공용 서버, 검토 지적) → 우리 비밀번호로 로그인되는지 확인
        status, _, _ = call("POST", f"{N8N}/rest/login", {"emailOrLdapLoginId": N8N_OWNER_EMAIL,
                                                           "password": env["N8N_OWNER_PASSWORD"]})
        if status != 200:
            sys.exit(f"n8n 소유자 로그인 실패 ({status}): 다른 사람이 먼저 설정했을 수 있음. 중단")

    cred = [{"id": "mmBotToken", "name": "Mattermost 봇 토큰", "type": "httpHeaderAuth",
             "data": {"name": "Authorization", "value": f"Bearer {bot_token}"}}]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(cred, f)
        tmp = f.name
    try:
        copy_in(tmp, "/tmp/cred.json")
        result = n8n_exec("import:credentials", "--input=/tmp/cred.json")
        print("n8n 자격 증명:", result.splitlines()[-1] if result else "(출력 없음)")
    finally:
        os.unlink(tmp)
        subprocess.run(["docker", "exec", N8N_CONTAINER, "rm", "-f", "/tmp/cred.json"], check=False, capture_output=True)

    for wf in sorted((ROOT / "n8n" / "workflows").glob("*.json")):
        data = json.loads(wf.read_text(encoding="utf-8").replace("__MM_CHANNEL_ID__", channel_id))
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            tmp = f.name
        try:
            copy_in(tmp, "/tmp/wf.json")
            print(f"흐름 {wf.name}:", n8n_exec("import:workflow", "--input=/tmp/wf.json").splitlines()[-1])
        finally:
            os.unlink(tmp)
            subprocess.run(["docker", "exec", N8N_CONTAINER, "rm", "-f", "/tmp/wf.json"], check=False, capture_output=True)
    listing = n8n_exec("list:workflow")
    for line in listing.splitlines():
        if "|" in line:
            wf_id = line.split("|")[0].strip()
            out = n8n_exec("publish:workflow", f"--id={wf_id}")
            if "Unknown command" in out or "not found" in out.lower():
                out = n8n_exec("update:workflow", f"--id={wf_id}", "--active=true")
            print(f"흐름 활성화 {wf_id}:", out.splitlines()[-1] if out else "")


def main() -> None:
    env = load_env()
    channel_id, bot_token = mattermost(env)
    n8n(load_env(), channel_id, bot_token)
    print("완료. n8n 활성화를 반영하려면 n8n 컨테이너를 다시 시작한다 (make pipeline-up 또는 docker restart)")


if __name__ == "__main__":
    main()

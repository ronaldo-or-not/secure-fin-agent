#!/usr/bin/env python3
"""[서버] 파이프라인 초기 설정 (한 번, 다시 돌려도 이미 있는 것은 건너뜀). 비밀값은 화면에 출력하지 않는다.

1. Mattermost: 관리자(첫 사용자) → 팀 fin-ops → 채널 incidents → 봇 sfa-agent와 토큰,
   시연용 사람 계정 verifier1(검증자)·approver1(승인자) (Day 12)
2. n8n: 소유자 계정 → 자격 증명(암호화 저장: 접수 API 토큰, 알림 웹훅 토큰. Day 19부터 봇 토큰 없음) → n8n/workflows/*.json 가져오기·활성화.
   이 저장소에 없는 흐름(Day 8 시연 흐름 등)은 비활성화한다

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
    # Day 19: 봇 토큰은 실행기만 쓴다. Day 12~18에는 n8n 자격 증명에 있었으므로 한 번 새로 발급하고 옛 토큰을 모두 폐기한다
    if not load_env().get("MM_BOT_TOKEN") or not load_env().get("MM_BOT_TOKEN_DAY19"):
        status, old, _ = call("GET", f"{MM}/users/{bot['id']}/tokens", token=token)
        for t in (old if status == 200 and isinstance(old, list) else []):
            call("POST", f"{MM}/users/tokens/revoke", {"token_id": t["id"]}, token=token)
        status, tok, _ = call("POST", f"{MM}/users/{bot['id']}/tokens", {"description": "runner (Day 19)"}, token=token)
        if status != 200:
            sys.exit(f"봇 토큰 생성 실패 ({status}): {tok}")
        save_env("MM_BOT_TOKEN", tok["token"])
        save_env("MM_BOT_TOKEN_DAY19", "1")
        print(f"봇 토큰 새로 발급, 옛 토큰 {len(old) if isinstance(old, list) else 0}개 폐기")
    save_env("MM_CHANNEL_ID", channel["id"])
    print("봇 sfa-agent: 팀·채널 가입, 토큰 저장 (.env.pipeline)")

    # 버튼 시연용 사람 계정: 검증자와 승인자는 다른 사람이어야 한다 (app.py가 같은 이름의 승인을 거부)
    # Day 19: 계정의 Mattermost 사용자 id를 역할로 등록한다 (SFA_VERIFIERS·SFA_APPROVERS, 접수 API가 버튼 권한을 확인)
    for username, key, role in (("verifier1", "MM_VERIFIER_PASSWORD", "SFA_VERIFIERS"),
                                ("approver1", "MM_APPROVER_PASSWORD", "SFA_APPROVERS")):
        status, user, _ = call("GET", f"{MM}/users/username/{username}", token=token)
        if status != 200:
            status, user, _ = call("POST", f"{MM}/users", {"email": f"{username}@fin-service.invalid",
                                                           "username": username, "password": env[key]}, token=token)
            if status != 201:
                sys.exit(f"{username} 생성 실패 ({status})")
        call("POST", f"{MM}/teams/{team['id']}/members", {"team_id": team["id"], "user_id": user["id"]}, token=token)
        call("POST", f"{MM}/channels/{channel['id']}/members", {"user_id": user["id"]}, token=token)
        save_env(role, user["id"])
        print(f"사람 계정 {username}: 팀·채널 가입, 역할 {role} 등록")
    return channel["id"], load_env()["MM_BOT_TOKEN"]


def copy_in(src: str, dest: str) -> None:
    """파일을 컨테이너 안에서 n8n 사용자(node)로 써 넣는다 (권한 600, 토큰이 들어 있으므로).

    Day 12: n8n 컨테이너가 읽기 전용이 되어 docker cp가 실패한다 (/tmp는 tmpfs) → 표준 입력으로 넘겨 컨테이너 안에서 쓴다.
    """
    with open(src, "rb") as f:
        subprocess.run(["docker", "exec", "-i", N8N_CONTAINER, "sh", "-c", f"umask 077 && cat > {dest}"], stdin=f,
                       check=True, capture_output=True)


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

    def header(cred_id: str, name: str, header_name: str, value: str) -> dict:
        return {"id": cred_id, "name": name, "type": "httpHeaderAuth", "data": {"name": header_name, "value": value}}

    # Day 19: n8n은 알림 접수만 한다 → 봇 토큰·결과 웹훅 토큰을 주지 않는다. 예전에 넣은 값은 같은 id로 덮어 무효 값으로 바꾼다
    # (n8n 자격 증명 저장소에 실제 봇 토큰이 남지 않게. 봇 토큰 자체도 mattermost()에서 새로 발급하고 옛 것은 폐기)
    cred = [header("sfaApiToken", "접수 API 토큰", "Authorization", f"Bearer {env['API_TOKEN']}"),
            header("alertWebhookAuth", "알림 웹훅 토큰", "X-SFA-Token", env["ALERT_WEBHOOK_TOKEN"]),
            header("mmBotToken", "(Day 19 폐기) Mattermost 봇 토큰", "Authorization", "revoked"),
            header("resultWebhookAuth", "(Day 19 폐기) 결과 웹훅 토큰", "X-SFA-Token", "revoked")]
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
    ours = {json.loads(wf.read_text(encoding="utf-8")).get("id")
            for wf in (ROOT / "n8n" / "workflows").glob("*.json")}
    listing = n8n_exec("list:workflow")
    for line in listing.splitlines():
        if "|" in line:
            wf_id = line.split("|")[0].strip()
            # 저장소에 없는 흐름은 끈다 (Day 8 alert-hello는 인증 없이 메신저에 게시했다)
            out = n8n_exec("publish:workflow" if wf_id in ours else "unpublish:workflow", f"--id={wf_id}")
            print(f"흐름 {'활성화' if wf_id in ours else '비활성화'} {wf_id}:", out.splitlines()[-1] if out else "")


def rotate_action_secret() -> None:
    """Day 19 검토: 버튼 토큰 서명 키는 Day 12~18에 실행기에 있었고, n8n 실행 기록에 옛 토큰이 남았을 수 있다 → 한 번 교체한다.
    교체 전에 게시한 승인 요청의 버튼은 동작하지 않는다 (다시 처리해야 함). 접수 API를 다시 띄워야 반영된다."""
    import secrets
    if load_env().get("ACTION_SECRET_DAY19"):
        return
    save_env("ACTION_SECRET", secrets.token_hex(32))
    save_env("ACTION_SECRET_DAY19", "1")
    print("버튼 토큰 서명 키 교체 (접수 API를 다시 띄울 것)")


def main() -> None:
    rotate_action_secret()
    env = load_env()
    channel_id, bot_token = mattermost(env)
    n8n(load_env(), channel_id, bot_token)
    print("완료. n8n 활성화를 반영하려면 n8n 컨테이너를 다시 시작한다 (make pipeline-up 또는 docker restart)")


if __name__ == "__main__":
    main()

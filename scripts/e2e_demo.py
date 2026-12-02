#!/usr/bin/env python3
"""[서버] Day 14 끝까지 시연: 운영 중인 fin-service의 장애 → 알림 → n8n → 접수 → Agent → 승인 요청 → 2단계 승인 → 반영 → 감사 로그.

    python3 scripts/e2e_demo.py setup  --deployed ~/sfa-e2e/deployed      # DEMO 장애가 든 배포 저장소 (한 번)
    python3 scripts/e2e_demo.py run    --deployed ~/sfa-e2e/deployed --attempts 3

사람의 클릭 두 번은 이 스크립트가 아래 규칙으로 대신 누른다 (사람 계정 두 개로 Mattermost 버튼 API를 부름). 실제 사람의 판단이 아니고,
직무 분리도 계정 단위다. Day 14~23의 배포 담당은 접수 API 컨테이너에 docker exec로 반영을 요청했다 (docker 그룹 = 호스트 root).
Day 24: 배포 담당은 docker 없이 배포 토큰 하나로 반영을 요청하고, --isolated면 bwrap 안에서 돈다 (scripts/run_deployer_isolated.sh).

자동으로 도는 것 (이 스크립트가 띄우기만 하는 별도 프로세스)
- 실행기(runner, 계속 실행): 큐 → Agent(작업 공간 = 배포 저장소 HEAD 복제) → 결과 알림
- 배포 담당(deployer, 계속 실행): fin-service를 띄우고, 승인된 장애를 스테이징 테스트 → 반영 요청 → 재배포 → 스모크
이 스크립트가 하는 것: 장애 요청 한 번 보내기, 사람의 클릭 두 번(검증자 [검증 완료], 승인자 [승인]), 지켜보고 기록하기.

검증자의 판단 규칙 v2 (인용하는 실행 전에 정함, 결과를 보고 바꾸지 않는다):
  수정안 경고·정책 거부가 있으면 [반려]. 없으면
  - 재현 테스트가 유효한 수정안(fixed_candidate) → [검증 완료]
  - 근거 약함(unverified_candidate) → 스테이징(배포 저장소 복제 + diff)에서 장애 요청을 다시 보내 정상(200)이면 [검증 완료], 아니면 [반려]
  승인자는 검증된 것을 [승인]. 시도 횟수는 --attempts로 미리 정하고 결과를 전부 기록한다 (k/N).
  v1은 "fixed_candidate만 검증"이었다. 시험 실행(day14-shakeout)에서 Agent가 두 번 다 올바른 한 줄 수정을 냈는데도 전부 반려됐다:
  알림을 내는 장애는 처리되지 않은 예외라서 재현 테스트가 assert가 아닌 예외(TypeError)로 실패하고, 해시 고정된 graph.py는
  이것을 '테스트가 잘못됨'으로 판정한다 (재현 유효 = AssertionError만). graph.py를 고치면 8시간 뮤테이션 재측정이 필요해서,
  사람 검증자가 하는 확인(스테이징에서 다시 해 보기)을 규칙으로 넣었다 (사용자 결정, 2026-11-30).
  v2의 한계: '예외가 사라졌는가(200)'만 본다. 값이 틀린 수정(예: 0.11)도 200이고 스모크도 통과한다. 응답 본문은 보지 않는다.
  fixed_candidate는 재현 없이 검증한다(재현 테스트가 그 역할). 승인자는 검증된 것을 조건 없이 승인한다
시도 사이: 장애가 끝 상태(반려·실패)가 된 뒤 n8n 중복 제거 창(1분)을 기다린다. 같은 장애가 다시 오면 접수 API가 재발로 새 장애를 만든다.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
spec = importlib.util.spec_from_file_location("pipeline_demo", ROOT / "scripts" / "pipeline_demo.py")
pd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pd)

PORT = 11550
WAIT_AGENT_S = 20 * 60


def trigger(trig: dict) -> int:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}{trig['path']}", method=trig["method"],
                                 data=json.dumps(trig["json"]).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def wait_for(cond, timeout: float, every: float = 2.0):
    t = time.time()
    while time.time() - t < timeout:
        v = cond()
        if v:
            return v
        time.sleep(every)
    return None


def newest_incident(s, since: float, endpoint: str) -> str | None:
    best = None
    for key in s.r.scan_iter("incident:*", count=500):
        if key.count(":") != 1:
            continue
        data = s.r.hgetall(key)
        if "created_at" not in data:   # 옛 시연이 남긴 불완전한 키 (필드 일부만 있음)는 건너뛴다 (Day 19 시험 실행에서 중단됨)
            continue
        payload = json.loads(data.get("payload") or "{}")
        created = time.mktime(time.strptime(data["created_at"][:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
        if payload.get("endpoint") == endpoint and created >= since - 2 and (best is None or created > best[0]):
            best = (created, key.split(":", 1)[1])
    return best[1] if best else None


def press(e: dict, s, incident_id: str, who: str, password_key: str, action: str) -> dict:
    token = pd.login(who, e[password_key])
    post = pd.find_post(token, e["MM_CHANNEL_ID"], incident_id)
    before = str(s.state(incident_id))
    status, _, _ = pd.call("POST", f"{pd.MM}/posts/{post['id']}/actions/{action}", {}, {"Authorization": f"Bearer {token}"})
    time.sleep(1)
    return {"who": who, "action": action, "state_before": before, "mattermost_status": status,
            "state_after": str(s.state(incident_id)), "at": time.time()}


def staging_replay(deployed: Path, diff: str, trig: dict, backend: str = "bwrap") -> int | str:
    """배포 저장소 복제에 diff를 적용하고 장애 요청을 다시 보낸다. 샌드박스(bwrap)의 pytest로 (Day 14 검토 후:
    처음엔 호스트에서 바로 실행해서, diff가 넣은 코드가 승인 전에 운영자 권한으로 실행됐다). 200이면 200."""
    import tempfile

    from secure_fin_agent.e2e.staging import replay_in_sandbox, stage
    with tempfile.TemporaryDirectory(prefix="sfa-verify-") as tmp:
        ws = Path(tmp) / "ws"
        try:
            stage(deployed, diff, ws)
        except subprocess.CalledProcessError:
            return "diff 적용 실패"
        out = replay_in_sandbox(ws, trig, backend)
        return 200 if out.get("status") == "passed" else f"{out.get('status')}: {(out.get('summary') or '')[:120]}"


def verifier_decides(result: dict, deployed: Path, trig: dict, backend: str = "bwrap") -> tuple[str, str]:
    from secure_fin_agent.e2e.staging import diff_policy
    if result.get("warnings") or result.get("policy_denied"):
        return "reject", "수정안 경고 또는 정책 거부 있음"
    if result.get("diff") and (reason := diff_policy(result["diff"])):
        return "reject", f"diff 범위 밖 변경: {reason}"
    if result.get("agent_status") == "fixed_candidate":
        return "verify", "재현 테스트 유효, 경고 없음"
    if result.get("agent_status") == "unverified_candidate" and result.get("diff") and not result.get("diff_truncated"):
        code = staging_replay(deployed, result["diff"], trig, backend)
        return ("verify" if code == 200 else "reject"), f"근거 약함 → 스테이징 재현 요청 {code}"
    return "reject", f"수정안 없음 ({result.get('agent_status')})"


def setup(deployed: Path) -> None:
    from secure_fin_agent.e2e.scenario import prepare_deployed
    print("배포 저장소:", deployed, "커밋", prepare_deployed(deployed)[:12])


def run_attempts(deployed: Path, attempts: int, isolated: bool = False, day: str = "day14") -> None:
    from secure_fin_agent.e2e.deployer import head
    from secure_fin_agent.e2e.scenario import DEMO
    e, s = pd.env(), pd.store()
    out_dir = pd.OUT
    out_dir.mkdir(parents=True, exist_ok=True)
    logs = {n: (out_dir / f"{n}.log").open("a") for n in ("runner", "deployer")}
    record_path = out_dir / "deployer.jsonl"
    py = [str(ROOT / ".venv" / "bin" / "python"), "-m"]
    deployer_args = ["--deployed", str(deployed), "--record", str(record_path), "--port", str(PORT)]
    # Day 24: --isolated면 배포 담당도 bwrap 안에서 (배포 담당용 키 3개만, docker 소켓·홈 가림, 스테이징 테스트는 대리).
    # 격리하지 않을 때도 docker는 쓰지 않는다: 접수 API 주소는 이 스크립트(운영자)가 찾아 넘긴다
    deployer_cmd = (["bash", str(ROOT / "scripts" / "run_deployer_isolated.sh"), *deployer_args] if isolated
                    else [*py, "secure_fin_agent.e2e.deployer", *deployer_args, "--api-url", api_url()])
    deployer = subprocess.Popen(deployer_cmd, cwd=ROOT, stdout=logs["deployer"], stderr=subprocess.STDOUT)
    runner_args = ["--name", "worker-e2e", "--deployed", str(deployed)]
    # Day 19: --isolated면 실행기를 bwrap 안에서 (scripts/run_runner_isolated.sh: 실행기용 키만, docker 소켓·홈 가림, 테스트는 대리)
    runner_cmd = (["bash", str(ROOT / "scripts" / "run_runner_isolated.sh"), *runner_args] if isolated
                  else [*py, "secure_fin_agent.orchestrator.runner", *runner_args])
    runner = subprocess.Popen(runner_cmd, cwd=ROOT, stdout=logs["runner"], stderr=subprocess.STDOUT)
    rows = []
    try:
        if not wait_for(_up, 90):
            raise SystemExit("fin-service가 뜨지 않음")
        for n in range(1, attempts + 1):
            row = {"attempt": n, "deployed_head_before": head(deployed)}
            t0 = time.time()
            row["trigger_status"] = trigger(DEMO["trigger"])
            iid = wait_for(lambda t0=t0: newest_incident(s, t0, f"{DEMO['trigger']['method']} {DEMO['trigger']['path']}"), 120)
            row["incident_id"] = iid
            if not iid:
                row["outcome"] = "접수 안 됨"
                rows.append(row)
                break
            row["received_s"] = round(time.time() - t0, 1)
            state = wait_for(lambda iid=iid: (st := str(s.state(iid))) in ("awaiting_verification", "failed") and st, WAIT_AGENT_S, 5)
            row["agent_done_s"] = round(time.time() - t0, 1)
            incident = s.get(iid)
            row["agent_result"] = {k: (incident["result"] or {}).get(k) for k in
                                   ("agent_status", "root_cause", "stop_reason", "warnings", "policy_denied", "deployed_head",
                                    "attempts", "repro_valid", "diff")}
            notified = wait_for(lambda iid=iid, state=state: s.r.hexists(f"incident:{iid}", f"notified_{state}"), 60)
            row["notified"] = bool(notified)
            if state != "awaiting_verification":
                row["outcome"] = f"Agent 결과 {state}"
            else:
                action, why = verifier_decides(incident["result"] or {}, deployed, DEMO["trigger"])
                row["verifier_rule"] = why
                clicks = [press(e, s, iid, "verifier1", "MM_VERIFIER_PASSWORD", action)]
                if action == "verify" and clicks[0]["state_after"] == "awaiting_approval":
                    clicks.append(press(e, s, iid, "approver1", "MM_APPROVER_PASSWORD", "approve"))
                row["clicks"] = clicks
                if clicks[-1]["state_after"] == "approved":
                    final = wait_for(lambda iid=iid: str(s.state(iid)) == "deployed" and _deployer_done(record_path, iid), 600, 3)
                    row["deployer"] = _deployer_done(record_path, iid)
                    row["deployed_s"] = round(time.time() - t0, 1)
                    row["after_trigger_status"] = trigger(DEMO["trigger"])
                    row["outcome"] = "반영" if final and row["deployer"]["step"] == "deployed" else "반영 안 됨"
                else:
                    row["outcome"] = f"검증자 {action}"
            inc = s.get(iid)
            row["final_state"] = inc["state"]
            row["history"] = [{k: h.get(k) for k in ("from", "to", "actor", "note")} for h in inc["history"]]
            row["audit"] = pd.api_call("GET", f"/incidents/{iid}/audit")["body"]   # 운영자 경로 (이 스크립트는 격리 밖)
            row["deployed_head_after"] = head(deployed)
            rows.append(row)
            print(json.dumps({k: row.get(k) for k in ("attempt", "incident_id", "outcome", "agent_done_s", "deployed_s",
                                                       "after_trigger_status", "audit")}, ensure_ascii=False), flush=True)
            if row["outcome"] == "반영":
                break
            time.sleep(65)   # n8n 중복 제거 창 (1분)
    finally:
        for p in (runner, deployer):
            p.terminate()
            try:
                p.wait(timeout=60)
            except subprocess.TimeoutExpired:
                p.kill()
    record = {"kind": "e2e", "attempts_planned": attempts, "rows": rows, "clicks_by": "시연 스크립트 (고정 규칙 v2, 사람 판단 아님)",
              "deployed": sum(r.get("outcome") == "반영" for r in rows), "tried": len(rows), "runner_isolated": isolated,
              "deployer_isolated": isolated}
    print("기록:", pd.save("e2e", record, day=day).relative_to(ROOT))


def api_url() -> str:
    """접수 API 컨테이너 주소 (운영자 쪽에서 조회). 배포 담당은 docker를 쓰지 않으므로 이 값을 받아서 쓴다."""
    ips = subprocess.run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", "sfa-pipeline-api-1"],
                         capture_output=True, text=True, check=True).stdout.split()
    if len(ips) != 1:
        raise SystemExit(f"접수 API 컨테이너 IP가 하나가 아님: {len(ips)}개")
    return f"http://{ips[0]}:8000"


def _up() -> bool:
    try:
        return pd.call("GET", f"http://127.0.0.1:{PORT}/health")[0] == 200
    except OSError:
        return False


def _deployer_done(path: Path, iid: str) -> dict | None:
    if not path.exists():
        return None
    rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    return next((r for r in reversed(rows) if r["incident_id"] == iid), None)


def main() -> None:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("setup", "run"):
        sp = sub.add_parser(name)
        sp.add_argument("--deployed", type=Path, required=True)
        if name == "run":
            sp.add_argument("--attempts", type=int, default=3)
            sp.add_argument("--isolated", action="store_true", help="실행기(Day 19)와 배포 담당(Day 24)을 bwrap 안에서")
            sp.add_argument("--day", default="day14", help="기록 폴더 (data/pipeline/<day>)")
    args = p.parse_args()
    if args.cmd == "setup":
        setup(args.deployed.expanduser())
    else:
        run_attempts(args.deployed.expanduser(), args.attempts, args.isolated, args.day)


if __name__ == "__main__":
    main()

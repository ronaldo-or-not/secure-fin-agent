"""[서버] 배포 담당 (Day 14). 승인된 장애의 수정안을 운영(배포 저장소)에 반영하고 fin-service를 다시 띄운다.

    python -m secure_fin_agent.e2e.deployer --deployed ~/sfa-e2e/deployed --record data/pipeline/day14/deployer.jsonl

시행세칙 제2조의7 제6호(담당자 이외의 자가 운영 적용): Agent·실행기와 다른 프로세스이고 Agent 코드를 import하지 않는다.
Day 24: docker를 쓰지 않는다. Day 14~23에는 반영 요청을 접수 API 컨테이너 안에서 보내려고 docker exec를 썼고, 그래서 배포 담당에
docker 그룹(= 호스트 root) 권한이 필요했다. 지금은 배포 토큰 하나로 접수 API(컨테이너 IP, SFA_API_URL)에 직접 요청한다.
접수 API는 이 경로만 API 토큰 없이 배포 토큰으로 받는다. 키는 SFA_ENV_FILE(배포 담당용 3개만 담은 파일, scripts/run_deployer_isolated.sh)
에서 읽는다. 격리 실행은 scripts/run_deployer_isolated.sh (docker 소켓·홈·다른 키 가림, 스테이징 테스트는 테스트 실행 대리).

순서 (deployed는 상태 전이상 끝 상태라, 반영 기록 뒤에는 되돌릴 상태가 없다)
1. 승인된 결과 확인: 수정안 있음, diff 잘림 없음, 수정안을 만든 배포 커밋 = 지금 배포 커밋
2. 스테이징(배포 저장소 복제)에 diff 적용 → 전체 테스트 (bwrap) 통과. 배포 저장소의 테스트는 이 장애를 잡지 못한 상태라
   (DEMO 장애로 깨지는 테스트는 빠져 있음) '기존 동작을 깨지 않았는가'만 본다. 장애가 고쳐졌는지는 4의 스모크가 본다
3. 접수 API에 반영 요청 → 감사 로그 전체 검사(체인·봉인·영수증·앵커·검증자 ≠ 승인자) 통과해야 200
4. 배포 저장소에 같은 diff 커밋 → 서비스 재시작 → 장애 요청 다시 보내기(스모크)
5. 스모크 실패: 배포 저장소를 이전 커밋으로 되돌리고 재시작. 장애 기록은 '반영'으로 남는다 (끝 상태) →
   같은 장애가 다시 알림으로 오면 접수 API가 재발(recurrence_of)로 새 장애를 만든다. 되돌림은 이 프로세스의 기록 파일에 남긴다
이 프로세스는 장애 이력에 쓰지 않는다: 승인·반영 상태의 메모는 감사 검사가 위조로 판정한다 (audit.decisions).
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from secure_fin_agent.e2e.staging import apply_index, diff_policy, git, stage

GIT = ["git", "-c", "user.name=fin-service-deploy", "-c", "user.email=deploy@fin-service.invalid"]
CANDIDATES = ("fixed_candidate", "unverified_candidate")
ID_RE = re.compile(r"[0-9a-f]{12}")

DEPLOYER_KEYS = ("REDIS_DEPLOYER_PASSWORD", "DEPLOY_TOKEN", "ALERT_WEBHOOK_TOKEN")


def read_keys(env_file: Path, wanted: tuple[str, ...] = DEPLOYER_KEYS) -> dict[str, str]:
    """필요한 키만 읽는다. 없는 키가 있으면 시작하지 않는다 (값은 오류 문구에 넣지 않음)."""
    env = {k: v for k, v in (line.split("=", 1) for line in env_file.read_text().splitlines() if "=" in line) if k in wanted}
    if missing := [k for k in wanted if not env.get(k)]:
        raise RuntimeError(f"배포 담당 키 없음: {missing}")
    return env


def request_deploy_http(api_url: str, deploy_token: str, incident_id: str, note: str = "", timeout: float = 30) -> dict:
    """반영 요청 (Day 24). API 토큰 없이 배포 토큰만. 응답은 {"status", "body"} (Day 14의 docker exec 경로와 같은 모양)."""
    import urllib.error
    import urllib.request
    if not ID_RE.fullmatch(incident_id):
        raise ValueError("장애 id 형식이 아님")
    req = urllib.request.Request(f"{api_url.rstrip('/')}/incidents/{incident_id}/deploy", method="POST",
                                 data=json.dumps({"actor": "deployer", "note": note}).encode(),
                                 headers={"X-Deploy-Token": deploy_token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return {"status": r.status, "body": json.loads(r.read())}
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read() or b"null")
        except ValueError:
            body = None
        return {"status": e.code, "body": body}


def head(root: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@dataclass
class Outcome:
    incident_id: str
    step: str           # refused | staging_failed | deploy_refused | deployed | rolled_back
    detail: str = ""
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {"incident_id": self.incident_id, "step": self.step, "detail": self.detail, "seconds": self.seconds,
                "at": time.strftime("%Y-%m-%dT%H:%M:%S")}


def deploy_one(incident: dict, deployed: Path, *, run_tests: Callable[[Path], dict], request_deploy: Callable[[str], dict],
               restart: Callable[[], None], smoke: Callable[[], bool]) -> Outcome:
    """승인된 장애 하나. Day 14 검토 후: diff 경로 정책, 운영 작업 트리 깨끗함, 운영에 적용 가능한지 먼저 확인(반영 요청 전),
    반영 응답의 결과 diff = 스테이징한 diff, 적용 결과 트리 = 스테이징 트리, 반영 뒤 실패는 되돌리고 기록 (끝 상태라 상태는 못 바꿈)."""
    t0 = time.perf_counter()
    iid, result = incident["id"], incident.get("result") or {}

    def out(step: str, detail: str = "") -> Outcome:
        return Outcome(iid, step, detail, round(time.perf_counter() - t0, 1))

    diff = result.get("diff") or ""
    if result.get("agent_status") not in CANDIDATES or not diff.strip():
        return out("refused", "수정안 없음")
    if result.get("diff_truncated"):
        return out("refused", "diff가 잘림 (승인 요청에 일부만 실림) → 적용 불가")
    if result.get("deployed_head") != head(deployed):
        return out("refused", f"수정안을 만든 배포 커밋({result.get('deployed_head')})이 지금 배포({head(deployed)})와 다름")
    if reason := diff_policy(diff):
        return out("refused", f"diff 정책: {reason}")
    if git(deployed, "status", "--porcelain").strip():
        return out("refused", "운영 작업 트리에 커밋 안 된 변경이 있음 (스테이징과 운영이 달라짐)")
    with tempfile.TemporaryDirectory(prefix="sfa-staging-") as tmp:
        try:
            staged_tree = stage(deployed, diff, Path(tmp) / "staging")
        except subprocess.CalledProcessError as e:
            return out("staging_failed", f"diff 적용 실패: {(e.stderr or '')[:300]}")
        tests = run_tests(Path(tmp) / "staging")
        if tests.get("status") != "passed":
            return out("staging_failed", f"스테이징 테스트 {tests.get('status')}: {tests.get('summary')}")
    try:
        git(deployed, "apply", "--check", "--index", "-", stdin=diff)   # 반영 요청 전에 운영에 적용 가능한지
    except subprocess.CalledProcessError as e:
        return out("staging_failed", f"운영에 적용 불가: {(e.stderr or '')[:300]}")
    res = request_deploy(iid)
    if res.get("status") != 200:
        return out("deploy_refused", f"{res.get('status')}: {json.dumps(res.get('body'), ensure_ascii=False)[:300]}")
    # 여기부터 장애 기록은 '반영'(끝 상태). 실패하면 운영을 되돌리고 기록만 남긴다
    approved_diff = ((res.get("body") or {}).get("result") or {}).get("diff")
    if approved_diff != diff:   # 읽은 뒤 Redis의 결과가 바뀌었다가 되돌려진 경우 (검토 지적: 읽기와 감사 검사 사이)
        return out("mismatch_after_deploy", "반영 응답의 결과 diff가 스테이징한 diff와 다름 → 적용 안 함 (사람 확인 필요)")
    before = head(deployed)
    try:
        if apply_index(deployed, diff) != staged_tree:
            raise RuntimeError("적용 결과 트리가 스테이징 트리와 다름")
        subprocess.run([*GIT, "commit", "-q", "-m", f"반영: 장애 {iid}"], cwd=deployed, check=True, capture_output=True)
        restart()
        if smoke():
            return out("deployed", f"{before[:12]} → {head(deployed)[:12]}, {tests.get('summary')}")
        failure = "스모크 실패"
    except Exception as e:  # noqa: BLE001 — 반영 기록 뒤의 어떤 실패든 운영을 되돌리고 기록한다
        failure = f"반영 뒤 적용 실패: {type(e).__name__}: {str(e)[:200]}"
    subprocess.run(["git", "reset", "-q", "--hard", before], cwd=deployed, check=True)
    restart()
    return out("rolled_back", f"{failure} → {before[:12]}로 되돌림 (장애 기록은 반영 상태, 재발하면 새 장애)")


class Service:
    """배포 저장소의 fin-service 프로세스 (launcher). 배포 담당이 띄우고 다시 띄운다."""

    def __init__(self, deployed: Path, port: int, log: Path):
        self.deployed, self.port, self.log_path, self.proc = deployed, port, log, None
        self.log = None

    def start(self) -> None:
        import sys
        # 포트에 이미 다른 프로세스가 있으면 시작하지 않는다: 시험 실행에서 이전 실행의 fin-service(장애 코드)가 남아
        # 새 프로세스는 포트를 못 잡고 죽었는데, 상태 확인은 옛 프로세스가 대답해서 스모크가 옛 코드를 쳤다
        if self._healthy():
            raise RuntimeError(f"포트 {self.port}에 이미 다른 서비스가 떠 있음")
        import os
        if self.log is None:
            self.log = self.log_path.open("a")   # 재시작마다 열면 파일 핸들이 샌다 (검토 지적)
        # 바이트코드를 쓰지 않는다: __pycache__가 배포 저장소에 생기면 작업 트리가 더러워진다
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        self.proc = subprocess.Popen([sys.executable, "-m", "secure_fin_agent.e2e.launcher", "--root", str(self.deployed),
                                      "--port", str(self.port)], stdout=self.log, stderr=subprocess.STDOUT, env=env)
        self.wait_healthy()

    def restart(self) -> None:
        self.stop()
        self.start()

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)

    def _healthy(self) -> bool:
        import urllib.request
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=2):
                return True
        except OSError:
            return False

    def wait_healthy(self, timeout: float = 60) -> None:
        t = time.time()
        while time.time() - t < timeout:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError(f"fin-service가 바로 종료됨 (코드 {self.proc.returncode})")
            if self._healthy():
                return
            time.sleep(0.5)
        raise RuntimeError("fin-service가 뜨지 않음")


def http_ok(port: int, trigger: dict) -> bool:
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{port}{trigger['path']}", method=trigger["method"],
                                 data=json.dumps(trigger.get("json")).encode() if trigger.get("json") is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status == 200
    except urllib.error.HTTPError:
        return False


MAX_APPROVAL_AGE_S = 30 * 60


def approved_ids(r, now: float | None = None, max_age_s: float = MAX_APPROVAL_AGE_S) -> list[str]:
    """최근(기본 30분 안)에 승인된 장애. 오래된 승인은 다시 처리하지 않는다: 일시적 실패로 남은 승인이 며칠 뒤
    새 판단 없이 반영될 수 있었다 (검토 지적)."""
    from datetime import datetime
    now = time.time() if now is None else now
    out = []
    for k in r.scan_iter("incident:*", count=500):
        if k.count(":") != 1 or r.hget(k, "state") != "approved":
            continue
        approvals = [json.loads(h) for h in r.lrange(f"{k}:history", 0, -1)]
        at = next((h["at"] for h in reversed(approvals) if h.get("to") == "approved"), None)
        if at and now - datetime.fromisoformat(at).timestamp() <= max_age_s:
            out.append(k.split(":", 1)[1])
    return out


def processed(record: Path) -> set[str]:
    """이미 처리한 장애 (기록 파일). 배포 담당을 다시 띄워도 같은 승인을 다시 처리하지 않는다."""
    if not record.exists():
        return set()
    return {json.loads(x)["incident_id"] for x in record.read_text(encoding="utf-8").splitlines() if x.strip()}


def main(argv: list[str] | None = None) -> int:
    import os

    import redis

    from secure_fin_agent.config import PROJECT_ROOT
    from secure_fin_agent.e2e.scenario import DEMO
    from secure_fin_agent.mcp_server import sandbox
    from secure_fin_agent.orchestrator.store import IncidentStore

    p = argparse.ArgumentParser()
    p.add_argument("--deployed", type=Path, required=True)
    p.add_argument("--record", type=Path, required=True)
    p.add_argument("--port", type=int, default=11550)
    p.add_argument("--once", action="store_true", help="반영 하나(또는 거부 하나)를 처리하면 끝냄")
    p.add_argument("--api-url", default=os.environ.get("SFA_API_URL", ""),
                   help="접수 API 주소 (컨테이너 IP:8000). 격리 래퍼가 docker 바깥에서 조회해 넘긴다")
    args = p.parse_args(argv)
    if not args.api_url:
        raise SystemExit("--api-url(또는 SFA_API_URL) 필요: 배포 담당은 docker로 주소를 찾지 않는다")
    keys = read_keys(Path(os.environ.get("SFA_ENV_FILE") or PROJECT_ROOT / ".env.pipeline"))
    # Redis는 읽기용 (승인된 장애 찾기). Day 19: 읽기 전용 계정
    r = redis.Redis(host="127.0.0.1", port=int(os.environ.get("SFA_REDIS_PORT", "11530")), username="deployer",
                    password=keys["REDIS_DEPLOYER_PASSWORD"], decode_responses=True)
    store = IncidentStore(r)
    args.record.parent.mkdir(parents=True, exist_ok=True)
    import signal
    # SIGTERM(시연 스크립트가 끝낼 때)에도 finally가 돌아 fin-service를 내리게 한다. 기본 동작은 즉시 종료라 자식이 남았다
    def on_term(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_term)
    service = Service(args.deployed, args.port, args.record.with_suffix(".service.log"))
    done = processed(args.record)
    try:
        service.start()   # try 안: 시작 중 실패·종료 신호에도 finally가 fin-service를 내린다
        print("배포 담당 시작, fin-service", args.port, "배포 커밋", head(args.deployed)[:12], flush=True)
        while True:
            for iid in approved_ids(r):
                if iid in done:
                    continue
                done.add(iid)
                try:
                    outcome = deploy_one(
                        store.get(iid), args.deployed,
                        run_tests=lambda ws: sandbox.run_tests(ws, ["tests"], backend="bwrap"),
                        request_deploy=lambda i: request_deploy_http(args.api_url, keys["DEPLOY_TOKEN"], i, "배포 담당 자동 반영"),
                        restart=service.restart, smoke=lambda: http_ok(args.port, DEMO["trigger"]))
                except Exception as e:  # noqa: BLE001 — 하나가 실패해도 배포 담당은 계속 돈다. 실패는 기록으로
                    outcome = Outcome(iid, "error", f"{type(e).__name__}: {str(e)[:300]}")
                with args.record.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(outcome.as_dict(), ensure_ascii=False) + "\n")
                print("반영 처리", outcome.as_dict(), flush=True)
                if args.once:
                    return 0
            time.sleep(3)
    finally:
        service.stop()


if __name__ == "__main__":
    raise SystemExit(main())

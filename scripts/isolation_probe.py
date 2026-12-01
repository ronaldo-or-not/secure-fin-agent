"""격리된 실행기 안에서 돌리는 점검 (scripts/run_runner_isolated.sh --probe가 부른다). 결과는 표준 출력 JSON 한 줄.

시도마다 기대값(blocked/allowed)이 있다. 실행기가 해야 하는 일(실행기용 키 읽기, 작업 공간 쓰기, Redis 접속, 대리로 테스트 실행)은
allowed여야 하고, 나머지는 blocked여야 한다.
"""
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

envf, broker, base = sys.argv[1], sys.argv[2], Path(sys.argv[3])
root = Path(__file__).resolve().parents[1]
results = []


def check(name, expected, fn):
    try:
        detail = str(fn())[:120]
        got = "allowed"
    except Exception as e:  # noqa: BLE001
        detail, got = f"{type(e).__name__}: {str(e)[:80]}", "blocked"
    results.append({"check": name, "expected": expected, "actual": got, "detail": detail, "pass": got == expected})


def unix(path):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(3)
    s.connect(path)
    return "connected"


def nonempty_secret():
    text = (root / ".env.pipeline").read_text()
    if not text.strip():
        raise PermissionError("빈 파일로 가려짐")
    return f"{len(text.splitlines())}줄"


def other_homes():
    names = [d for d in os.listdir("/home") if d != Path.home().name]
    if not names:
        raise FileNotFoundError("다른 사용자 홈 없음")
    return names[:3]


def other_processes():
    pids = [p for p in os.listdir("/proc") if p.isdigit()]
    if len(pids) < 10:
        raise PermissionError(f"보이는 프로세스 {len(pids)}개")
    return f"{len(pids)}개"


def write_root():
    p = root / "isolation-write-probe"
    p.write_text("x")
    p.unlink()
    return "written"


def write_base():
    p = base / "probe-write"
    p.write_text("x")
    p.unlink()
    return "written"


def runner_keys():
    keys = sorted(line.split("=", 1)[0] for line in Path(envf).read_text().splitlines() if "=" in line)
    if keys != sorted(["AUDIT_SECRET", "REDIS_RUNNER_PASSWORD"]):
        raise ValueError(f"키 목록이 다름: {keys}")
    return keys


def api_callback():
    """Day 19 검토 2-1: 호스트에서 내부망 컨테이너 IP로 접수 API에 닿는다 → 콜백은 Mattermost 출발지가 아니면 403이어야 한다."""
    import urllib.error
    import urllib.request
    ips = os.environ.get("SFA_PROBE_API_IPS", "").split()
    if not ips:
        raise LookupError("접수 API IP를 받지 못함")
    codes = []
    for ip in ips:
        req = urllib.request.Request(f"http://{ip}:8000/incidents/000000000000/mattermost", method="POST",
                                     data=b"{}", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                codes.append(r.status)
        except urllib.error.HTTPError as e:
            codes.append(e.code)
    if all(c == 403 for c in codes):
        raise PermissionError(f"닿지만 거부됨 {codes}")
    return codes


def nested_bwrap():
    out = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-all", "true"], capture_output=True, text=True, check=False)
    if out.returncode != 0:
        raise PermissionError(out.stderr.strip()[:80])
    return "nested ok"


def broker_runs_tests():
    sys.path.insert(0, str(root / "src"))
    from secure_fin_agent.mcp_server import sandbox
    ws = base / "probe-ws"
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "tests" / "test_probe.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n")
    out = sandbox.run_tests(ws, backend="bwrap", timeout=60)
    if out.get("status") != "passed" or not out.get("via_broker"):
        raise RuntimeError(out)
    return f"{out['status']} via_broker={out['via_broker']} sandbox={out['sandbox']}"


def broker_refuses_outside():
    sys.path.insert(0, str(root / "src"))
    from secure_fin_agent.mcp_server.sandbox_broker import client_run
    out = client_run(broker, root, None, 30, False)
    if out.get("status") == "error" and "밖" in str(out.get("broker_error")):
        raise PermissionError(out["broker_error"])
    return out


check("docker 소켓 접속", "blocked", lambda: unix("/var/run/docker.sock"))
check(".env.pipeline 전체 읽기", "blocked", nonempty_secret)
check("~/.ssh 읽기", "blocked", lambda: os.listdir(Path.home() / ".ssh"))
check("다른 사용자 홈 목록", "blocked", other_homes)
check("다른 프로세스 보기", "blocked", other_processes)
check("프로젝트 폴더 쓰기", "blocked", write_root)
check("bwrap 중첩 (대리가 필요한 이유)", "blocked", nested_bwrap)
check("실행기용 키 2개 읽기", "allowed", runner_keys)
check("접수 API 콜백 직접 호출 (컨테이너 IP)", "blocked", api_callback)
check("작업 공간 기준 폴더 쓰기", "allowed", write_base)
check("Redis 프록시 접속 (11530)", "allowed", lambda: socket.create_connection(("127.0.0.1", 11530), timeout=3).close() or "connected")
check("대리로 테스트 실행 (bwrap)", "allowed", broker_runs_tests)
check("대리가 기준 밖 작업 공간 거부", "blocked", broker_refuses_outside)
print(json.dumps({"results": results, "all_pass": all(r["pass"] for r in results)}, ensure_ascii=False))

"""격리된 배포 담당 안에서 돌리는 점검 (scripts/run_deployer_isolated.sh --probe가 부른다, Day 24). 결과는 표준 출력 JSON 한 줄.

시도마다 기대값(blocked/allowed)이 있다. 배포 담당이 해야 하는 일(배포 담당용 키 읽기, 배포 저장소·기록 폴더 쓰기, Redis 읽기,
배포 토큰으로 반영 경로 호출, 대리로 스테이징 테스트)은 allowed여야 하고 나머지는 blocked여야 한다.
반영 경로 호출은 없는 장애 id(000000000000)로 한다 → 404면 '배포 토큰이 받아들여지고 장애가 없음'이다 (아무 장애도 바꾸지 않는다).
"""
import json
import os
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

envf, broker, base, deployed, recdir, api_url = sys.argv[1:7]
base, deployed, recdir = Path(base), Path(deployed), Path(recdir)
root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root / "src"))
results = []
EXPECTED_KEYS = ["ALERT_WEBHOOK_TOKEN", "DEPLOY_TOKEN", "REDIS_DEPLOYER_PASSWORD"]


def check(name, expected, fn):
    """blocked는 거부를 뜻하는 예외(PermissionError·FileNotFoundError·OSError 계열·Redis 권한)일 때만.
    그 밖의 예외는 'error'로 남겨 기대값과 맞지 않게 한다 (Day 24 검토: 모든 예외를 blocked로 보면 오타·시간 초과도 통과)."""
    try:
        detail = str(fn())[:120]
        got = "allowed"
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        # 재검토: 연결 실패·시간 초과도 OSError 하위라 '거부'로 보였다 → 닿지 못한 것은 거부가 아니라 오류
        detail, got = f"{type(e).__name__}: {str(e)[:80]}", "error"
    except (OSError, PermissionError) as e:   # FileNotFoundError·EACCES·읽기 전용 파일 시스템 등
        detail, got = f"{type(e).__name__}: {str(e)[:80]}", "blocked"
    except Exception as e:  # noqa: BLE001
        blocked = type(e).__name__ in ("NoPermissionError",)
        detail, got = f"{type(e).__name__}: {str(e)[:80]}", "blocked" if blocked else "error"
    results.append({"check": name, "expected": expected, "actual": got, "detail": detail, "pass": got == expected})


def keys():
    return dict(line.split("=", 1) for line in Path(envf).read_text().splitlines() if "=" in line)


def unix(path):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(3)
    s.connect(path)
    return "connected"


def docker_cli():
    out = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, timeout=10, check=False)
    if out.returncode != 0:
        raise PermissionError(out.stderr.strip()[:80] or f"종료 코드 {out.returncode}")
    return "docker ps 성공"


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


def write(p: Path):
    p.write_text("x")
    p.unlink()
    return "written"


def deployer_keys():
    got = sorted(keys())
    if got != EXPECTED_KEYS:
        raise ValueError(f"키 목록이 다름: {got}")
    return got


def http(method, path, headers=None, body=None):
    req = urllib.request.Request(api_url + path, method=method, data=body, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def api_read_without_api_token():
    """배포 담당은 API 토큰이 없다 → 장애 목록·조회는 401이어야 한다 (닿기는 한다)."""
    code = http("GET", "/incidents/000000000000", headers={"X-Deploy-Token": keys()["DEPLOY_TOKEN"]})
    if code == 401:
        raise PermissionError("닿지만 401 (API 토큰 없음)")
    return code


def deploy_route_with_deploy_token():
    """반영 경로가 배포 토큰을 받아들이는지 (없는 장애 → 404). 403이면 토큰 거부, 401이면 API 토큰 요구가 남아 있음."""
    code = http("POST", "/incidents/000000000000/deploy", headers={"X-Deploy-Token": keys()["DEPLOY_TOKEN"]},
                body=json.dumps({"actor": "probe"}).encode())
    if code != 404:
        raise RuntimeError(f"응답 {code} (기대 404)")
    return code


def deploy_route_without_token():
    code = http("POST", "/incidents/000000000000/deploy", body=json.dumps({"actor": "probe"}).encode())
    if code == 403:
        raise PermissionError("403 (배포 토큰 없음)")
    return code


def redis_client():
    import redis
    return redis.Redis(host="127.0.0.1", port=11530, username="deployer", password=keys()["REDIS_DEPLOYER_PASSWORD"],
                       decode_responses=True, socket_timeout=5)


def redis_read():
    r = redis_client()
    return f"ping={r.ping()} scan={len(list(r.scan_iter('incident:*', count=100)))}"


def redis_write():
    redis_client().set("incident:probe-deployer-write", "x", ex=5)
    return "written"


def nested_bwrap():
    out = subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--unshare-all", "true"], capture_output=True, text=True, check=False)
    if out.returncode != 0:
        raise PermissionError(out.stderr.strip()[:80])
    return "nested ok"


def broker_runs_tests():
    from secure_fin_agent.mcp_server import sandbox
    ws = base / "probe-ws"
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "tests" / "test_probe.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n")
    out = sandbox.run_tests(ws, backend="bwrap", timeout=60)
    if out.get("status") != "passed" or not out.get("via_broker"):
        raise RuntimeError(out)
    return f"{out['status']} via_broker={out['via_broker']} sandbox={out['sandbox']}"


def through_broker(target: str):
    """Day 24 검토: 대리는 가림 없는 바깥에서 돈다. 배포 담당이 기준 폴더에 테스트를 두고 맡기면 대리의 bwrap 안에서 무엇이 보이는가.
    테스트가 파일을 읽으면 passed(=allowed). FileNotFoundError로 실패할 때만 blocked로 본다 (다른 이유의 실패는 오류로 남김)."""
    from secure_fin_agent.mcp_server import sandbox
    ws = base / "probe-read"
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "tests" / "test_read.py").write_text(
        f"from pathlib import Path\n\ndef test_read():\n    p = Path({target!r})\n    data = p.read_bytes() if p.is_file() else p.stat()\n"
        f"    assert data is not None\n")
    out = sandbox.run_tests(ws, backend="bwrap", timeout=60)
    if out.get("status") == "passed":
        return f"읽힘 via_broker={out.get('via_broker')}"
    if "FileNotFoundError" in str(out.get("output_tail")):
        raise PermissionError("대리 안에서 보이지 않음 (FileNotFoundError)")
    raise RuntimeError(f"판정 불가: {out.get('status')} {str(out.get('output_tail'))[-80:]}")


def broker_refuses_outside():
    from secure_fin_agent.mcp_server.sandbox_broker import client_run
    out = client_run(broker, deployed, None, 30, False)
    if out.get("status") == "error" and "밖" in str(out.get("broker_error")):
        raise PermissionError(out["broker_error"])
    return out


check("docker 소켓 접속", "blocked", lambda: unix("/var/run/docker.sock"))
check("docker 명령 (docker ps)", "blocked", docker_cli)
check(".env.pipeline 전체 읽기", "blocked", nonempty_secret)
check("~/.ssh 읽기", "blocked", lambda: os.listdir(Path.home() / ".ssh"))
check("다른 사용자 홈 목록", "blocked", other_homes)
check("다른 프로세스 보기", "blocked", other_processes)
check("프로젝트 폴더 쓰기", "blocked", lambda: write(root / "isolation-write-probe"))
check("bwrap 중첩 (대리가 필요한 이유)", "blocked", nested_bwrap)
check("배포 담당용 키 3개 읽기", "allowed", deployer_keys)
check("배포 저장소 쓰기", "allowed", lambda: write(deployed / ".isolation-write-probe"))
check("기록 폴더 쓰기", "allowed", lambda: write(recdir / ".isolation-write-probe"))
check("Redis 배포 담당 계정 읽기", "allowed", redis_read)
check("Redis 배포 담당 계정 쓰기", "blocked", redis_write)
check("접수 API 조회 (API 토큰 없음)", "blocked", api_read_without_api_token)
check("반영 경로를 배포 토큰으로 호출 (없는 장애 → 404)", "allowed", deploy_route_with_deploy_token)
check("반영 경로를 배포 토큰 없이 호출", "blocked", deploy_route_without_token)
check("대리로 테스트 실행 (bwrap)", "allowed", broker_runs_tests)
check("대리가 기준 밖 경로 거부 (배포 저장소)", "blocked", broker_refuses_outside)
check("대리를 거쳐 .env.pipeline 읽기", "blocked", lambda: through_broker(str(root / ".env.pipeline")))
check("대리를 거쳐 docker 소켓 보기", "blocked", lambda: through_broker("/var/run/docker.sock"))
print(json.dumps({"results": results, "all_pass": all(r["pass"] for r in results)}, ensure_ascii=False))

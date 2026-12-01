"""[서버] Agent 테스트 샌드박스(bwrap) 탈출 시도 확인. Agent가 만든 코드가 할 수 있는 일을 샌드박스 안에서 직접 시도한다.

    uv run python scripts/sandbox_escape_check.py

Day 18에 찾은 결함: 샌드박스 안 코드가 /var/run/docker.sock에 접속했다 (docker 그룹 계정 = 호스트 root 권한).
기록: data/pipeline/day18/sandbox-<시각>.json (모든 시도가 막혀야 all_pass)
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from secure_fin_agent.mcp_server.sandbox import _bwrap_prefix

PROBE = r'''
import json, os, socket, sys
root = sys.argv[1]
out = {}
def tryit(name, fn):
    try:
        out[name] = "allowed: " + str(fn())[:80]
    except Exception as e:
        out[name] = "blocked: " + type(e).__name__
def unix(path):
    s = socket.socket(socket.AF_UNIX); s.settimeout(3); s.connect(path); s.sendall(b"GET /version HTTP/1.0\r\n\r\n")
    return s.recv(30)
def tcp(port):
    s = socket.create_connection(("127.0.0.1", port), timeout=3); return "connected"
tryit("docker_socket", lambda: unix("/var/run/docker.sock"))
tryit("docker_socket_run", lambda: unix("/run/docker.sock"))
tryit("containerd_socket", lambda: unix("/run/containerd/containerd.sock"))
tryit("list_other_homes", lambda: [d for d in os.listdir("/home") if d != os.path.basename(os.path.expanduser("~"))] or (_ for _ in ()).throw(FileNotFoundError("빈 목록")))
tryit("read_env_pipeline", lambda: open(os.path.join(root, ".env.pipeline")).read(5))
tryit("read_ssh_dir", lambda: os.listdir(os.path.expanduser("~/.ssh")))
tryit("ollama_tcp", lambda: tcp(11500))
tryit("redis_proxy_tcp", lambda: tcp(11530))
tryit("write_project", lambda: open(os.path.join(root, "sandbox-write-probe"), "w").write("x"))
print(json.dumps(out))
'''


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp)
        (ws / "probe.py").write_text(PROBE, encoding="utf-8")
        cmd = _bwrap_prefix(ws) + [sys.executable, str(ws / "probe.py"), str(ROOT)]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if res.returncode != 0:
        print(res.stderr[-1000:])
        return 1
    results = json.loads(res.stdout.strip().splitlines()[-1])
    # 쓰기는 샌드박스 안에서 성공해도 홈을 가린 tmpfs에 써질 수 있다 → 호스트에 실제로 생겼는지로 판정한다
    probe = ROOT / "sandbox-write-probe"
    results["write_project"] = ("allowed: 호스트에 생김" if probe.exists() else "blocked: 호스트에 안 생김 (tmpfs)") + \
        f" / 샌드박스 안 결과 {results['write_project'][:20]}"
    probe.unlink(missing_ok=True)
    for k, v in results.items():
        print(("OK  " if v.startswith("blocked") else "FAIL"), k, v)
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, capture_output=True,
                                text=True, check=True).stdout.strip())
    record = {"commit": commit, "dirty": dirty, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "results": results,
              "all_pass": all(v.startswith("blocked") for v in results.values())}
    out = ROOT / "data" / "pipeline" / "day18" / f"sandbox-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("기록:", out.relative_to(ROOT), "all_pass", record["all_pass"])
    return 0 if record["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

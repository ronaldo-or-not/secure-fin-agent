"""테스트 실행 대리 (Day 19). 실행기를 bwrap으로 가두면 그 안에서 Agent 테스트용 bwrap을 다시 만들 수 없다
(서버 AppArmor가 권한 없는 사용자 네임스페이스 중첩을 막음: kernel.apparmor_restrict_unprivileged_userns = 1).
그래서 테스트 실행만 바깥의 이 프로세스에 유닉스 소켓으로 맡긴다.

    python -m secure_fin_agent.mcp_server.sandbox_broker --socket /tmp/sfa-broker-<uid>/broker.sock --base /tmp/sfa-ws-<uid>

받는 것: {"workspace": 경로, "selectors": [...], "timeout": 초, "junit": true|false} 한 줄(JSON). 돌려주는 것: run_tests 결과 한 줄.
- 작업 공간은 --base 아래의 실제 경로만 (심볼릭 링크를 따라간 경로로 확인). 테스트 선택자 검사는 run_tests가 한다
- 실행은 항상 bwrap (backend를 요청에서 받지 않는다). 시간 상한은 300초를 넘지 않는다
- 이 프로세스는 비밀값을 읽지 않고, 시작할 때 환경 변수를 비운다 (scripts/run_runner_isolated.sh가 env -i로 띄움)
- 소켓은 0700 폴더 안에 두어 같은 OS 사용자만 접속할 수 있다
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import socketserver
from pathlib import Path

from secure_fin_agent.mcp_server import sandbox

MAX_REQUEST = 64 * 1024
MAX_TIMEOUT = 300


class BrokerError(Exception):
    pass


def check_request(req: object, base: Path) -> dict:
    if not isinstance(req, dict) or set(req) - {"workspace", "selectors", "timeout", "junit"}:
        raise BrokerError("요청 형식 오류")
    ws = Path(str(req.get("workspace", ""))).resolve()
    base = base.resolve()
    if not ws.is_relative_to(base) or ws == base or not ws.is_dir():
        raise BrokerError("허용된 작업 공간 밖")
    selectors = req.get("selectors") or ["tests"]
    if not isinstance(selectors, list) or not all(isinstance(s, str) for s in selectors) or len(selectors) > 50:
        raise BrokerError("테스트 선택자 형식 오류")
    timeout = req.get("timeout", MAX_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise BrokerError("시간 상한 형식 오류")
    if req.get("junit") not in (None, False):
        # 실행기는 junit을 쓰지 않는다. junit 파일은 샌드박스 안 코드가 쓸 수 있어서(FIFO 등) 바깥의 이 프로세스가 읽다 멈출 수 있었다
        raise BrokerError("junit 요청은 받지 않음")
    return {"workspace": ws, "selectors": selectors, "timeout": min(timeout, MAX_TIMEOUT), "junit": False}


def handle(raw: bytes, base: Path) -> dict:
    try:
        req = check_request(json.loads(raw.decode("utf-8")), base)
        out = sandbox.run_tests(req["workspace"], req["selectors"], backend="bwrap", timeout=req["timeout"], junit=req["junit"])
        return {**out, "via_broker": True}
    except (BrokerError, sandbox.SandboxError, ValueError, UnicodeDecodeError) as e:
        return {"status": "error", "broker_error": f"{type(e).__name__}: {e}", "sandbox": "bwrap", "via_broker": True}


def client_run(sock_path: str, workspace: Path, selectors: list[str] | None, timeout: int, junit: bool) -> dict:
    """실행기 쪽: 대리 프로세스에 요청하고 결과를 받는다 (sandbox.run_tests가 SFA_SANDBOX_BROKER가 있으면 부른다)."""
    body = json.dumps({"workspace": str(Path(workspace).resolve()), "selectors": selectors or ["tests"],
                       "timeout": timeout, "junit": bool(junit)}).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout + 60)
        s.connect(sock_path)
        s.sendall(body)
        s.shutdown(socket.SHUT_WR)
        chunks = []
        while chunk := s.recv(65536):
            chunks.append(chunk)
    return json.loads(b"".join(chunks).decode("utf-8"))


def serve(sock_path: Path, base: Path) -> None:
    sock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(sock_path.parent, 0o700)
    sock_path.unlink(missing_ok=True)

    class Handler(socketserver.StreamRequestHandler):
        timeout = 30   # 요청을 보내지 않고 연결만 잡고 있는 쪽이 대리를 막지 못하게 (Day 19 검토에서 재현)

        def handle(self):
            try:
                raw = self.rfile.read(MAX_REQUEST + 1)
            except OSError:   # 시간 초과
                return
            out = handle(raw, base) if len(raw) <= MAX_REQUEST else {"status": "error", "broker_error": "요청이 큼"}
            self.wfile.write(json.dumps(out, ensure_ascii=False).encode() + b"\n")

    class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    with Server(str(sock_path), Handler) as srv:
        os.chmod(sock_path, 0o600)
        print("테스트 실행 대리 시작:", sock_path, "작업 공간 기준", base, flush=True)
        srv.serve_forever()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--socket", type=Path, required=True)
    p.add_argument("--base", type=Path, required=True)
    args = p.parse_args(argv)
    args.base.mkdir(mode=0o700, parents=True, exist_ok=True)
    serve(args.socket, args.base)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

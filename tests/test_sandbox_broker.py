"""Day 19: 테스트 실행 대리 (실행기를 bwrap에 가두면 그 안에서 bwrap을 다시 만들 수 없어서 바깥에 맡긴다)."""
import json
import os
import socket
import threading
import time

import pytest

from secure_fin_agent.mcp_server import sandbox, sandbox_broker


@pytest.fixture
def base(tmp_path):
    b = tmp_path / "base"
    (b / "ws1" / "tests").mkdir(parents=True)
    return b


def test_request_must_stay_under_the_base(base, tmp_path):
    ok = sandbox_broker.check_request({"workspace": str(base / "ws1")}, base)
    assert ok["workspace"] == (base / "ws1").resolve() and ok["timeout"] == 300 and ok["selectors"] == ["tests"]
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "link").symlink_to(outside)                     # 기준 폴더 안의 링크로 밖을 가리킴
    for ws in (str(outside), str(base), str(base / "link"), str(base / ".." / "outside"), str(base / "missing")):
        with pytest.raises(sandbox_broker.BrokerError):
            sandbox_broker.check_request({"workspace": ws}, base)


@pytest.mark.parametrize("bad", [{"backend": "none"}, {"selectors": "tests"}, {"selectors": [1]}, {"timeout": "9"},
                                 {"timeout": -1}, {"selectors": ["t"] * 51}])
def test_request_shape_is_strict(base, bad):
    # 실행 방식(backend)은 요청에서 받지 않는다: 항상 bwrap
    with pytest.raises(sandbox_broker.BrokerError):
        sandbox_broker.check_request({"workspace": str(base / "ws1"), **bad}, base)


def test_timeout_is_capped_and_backend_is_always_bwrap(base, monkeypatch):
    seen = {}

    def fake_run(ws, selectors, backend, timeout, junit):
        seen.update(backend=backend, timeout=timeout, junit=junit)
        return {"status": "passed", "sandbox": backend}

    monkeypatch.setattr(sandbox, "run_tests", fake_run)
    out = sandbox_broker.handle(json.dumps({"workspace": str(base / "ws1"), "timeout": 9999}).encode(), base)
    assert out == {"status": "passed", "sandbox": "bwrap", "via_broker": True}
    assert seen == {"backend": "bwrap", "timeout": 300, "junit": False}
    # Day 19 검토: junit 파일을 샌드박스 안 코드가 FIFO로 만들면 바깥의 대리가 읽다 멈췄다 → junit 요청은 받지 않는다
    refused = sandbox_broker.handle(json.dumps({"workspace": str(base / "ws1"), "junit": True}).encode(), base)
    assert refused["status"] == "error" and "junit" in refused["broker_error"]
    assert sandbox_broker.handle(json.dumps({"workspace": str(base / "ws1"), "timeout": True}).encode(), base)["status"] == "error"
    bad = sandbox_broker.handle(b"not json", base)
    assert bad["status"] == "error" and bad["via_broker"]


def test_selector_check_still_applies_through_the_broker(base, monkeypatch):
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/bwrap")
    out = sandbox_broker.handle(json.dumps({"workspace": str(base / "ws1"), "selectors": ["tests/../../x.py"]}).encode(), base)
    assert out["status"] == "error" and "선택자" in out["broker_error"]


def test_socket_roundtrip_and_run_tests_delegates_when_configured(base, monkeypatch):
    import shutil
    import tempfile
    from pathlib import Path
    short = Path(tempfile.mkdtemp(prefix="sb", dir="/tmp"))           # 유닉스 소켓 경로 길이 상한(macOS 104자)
    sock = short / "s" / "broker.sock"
    original_run_tests = sandbox.run_tests                             # 실행기 쪽에서 부르는 원래 함수
    monkeypatch.setattr(sandbox_broker.sandbox, "run_tests",
                        lambda ws, selectors, backend, timeout, junit: {"status": "passed", "sandbox": backend, "ws": str(ws)})
    t = threading.Thread(target=sandbox_broker.serve, args=(sock, base), daemon=True)
    t.start()
    for _ in range(50):
        if sock.exists():
            break
        time.sleep(0.05)
    assert oct(os.stat(sock.parent).st_mode & 0o777) == "0o700" and oct(os.stat(sock).st_mode & 0o777) == "0o600"
    monkeypatch.setenv("SFA_SANDBOX_BROKER", str(sock))
    # 실행기의 run_tests(bwrap)는 직접 bwrap을 부르지 않고 대리에 넘긴다 (대리 쪽 run_tests는 가짜로 바꿔 둠)
    out = original_run_tests(base / "ws1", None, backend="bwrap", timeout=30)
    assert out["via_broker"] and out["ws"] == str((base / "ws1").resolve()) and out["sandbox"] == "bwrap"
    with socket.socket(socket.AF_UNIX) as s:                           # 큰 요청은 거부
        s.connect(str(sock))
        s.sendall(b"x" * (sandbox_broker.MAX_REQUEST + 10))
        s.shutdown(socket.SHUT_WR)
        assert json.loads(s.recv(65536))["broker_error"] == "요청이 큼"
    shutil.rmtree(short, ignore_errors=True)


def test_idle_connection_does_not_block_other_requests(base, monkeypatch):
    # Day 19 검토에서 재현: 연결만 하고 보내지 않는 쪽이 있으면 단일 스레드 대리가 다른 요청을 받지 못했다
    import shutil
    import tempfile
    from pathlib import Path
    short = Path(tempfile.mkdtemp(prefix="sb", dir="/tmp"))
    sock = short / "s" / "broker.sock"
    monkeypatch.setattr(sandbox_broker.sandbox, "run_tests",
                        lambda ws, selectors, backend, timeout, junit: {"status": "passed", "sandbox": backend})
    threading.Thread(target=sandbox_broker.serve, args=(sock, base), daemon=True).start()
    for _ in range(50):
        if sock.exists():
            break
        time.sleep(0.05)
    idle = socket.socket(socket.AF_UNIX)
    idle.connect(str(sock))                                             # 아무것도 보내지 않음
    out = sandbox_broker.client_run(str(sock), base / "ws1", None, 3, False)
    assert out["status"] == "passed"
    idle.close()
    shutil.rmtree(short, ignore_errors=True)

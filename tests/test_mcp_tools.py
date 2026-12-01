"""Day 6: MCP 툴 테스트. 공격 시도(경로 탈출, pytest 옵션 주입, 비밀 유출, 네트워크)를 먼저 검사한다.

bwrap 샌드박스 테스트는 Linux + bwrap에서만 돈다 (GPU 서버에서 실행해 확인).
"""
import asyncio
import os
import shutil
import sys
from pathlib import Path

import numpy as np
import pytest

from secure_fin_agent.config import PROJECT_ROOT
from secure_fin_agent.eval import incidents
from secure_fin_agent.mcp_server import sandbox
from secure_fin_agent.mcp_server.search import SearchIndex
from secure_fin_agent.mcp_server.workspace import Workspace, WorkspaceError

needs_bwrap = pytest.mark.skipif(not sys.platform.startswith("linux") or shutil.which("bwrap") is None,
                                 reason="bwrap 샌드박스는 Linux 전용")


@pytest.fixture(scope="module")
def ws_root(tmp_path_factory):
    return incidents.prepare("03", tmp_path_factory.mktemp("mcp") / "ws")


@pytest.fixture
def ws(ws_root):
    return Workspace(ws_root)


# ── 코드 읽기: 작업 공간 밖으로 못 나간다 ──────────────────────────

@pytest.mark.parametrize("bad", ["../secret.txt", "/etc/passwd", "fin_service/../../x", "", "a\x00b",
                                 ".git/config", "fin_service/.hidden"])
def test_read_code_rejects_escape_and_hidden(ws, bad):
    with pytest.raises(WorkspaceError):
        ws.read_code(bad)


def test_read_code_rejects_symlink_to_outside(ws_root, tmp_path):
    secret = tmp_path / "secret.py"
    secret.write_text("KEY = 'leak'")
    link = ws_root / "fin_service" / "link.py"
    link.symlink_to(secret)
    try:
        with pytest.raises(WorkspaceError, match="밖"):
            Workspace(ws_root).read_code("fin_service/link.py")
    finally:
        link.unlink()


def test_read_code_symbol_and_line_numbers(ws):
    out = ws.read_code("fin_service/fx.py", symbol="FxRates.quote")
    assert out["text"].splitlines()[0].split()[1:3] == ["def", "quote(self,"]
    assert out["text"].splitlines()[0].strip().startswith(str(out["start"]))
    with pytest.raises(WorkspaceError, match="찾지 못함"):
        ws.read_code("fin_service/fx.py", symbol="FxRates.없는메서드")


def test_read_code_limits(ws):
    out = ws.read_code("fin_service/main.py", start=1, end=10_000)
    assert out["end"] - out["start"] < 400
    binary = ws.root / "fin_service" / "blob.bin"
    binary.write_bytes(b"\x00\x01")
    try:
        with pytest.raises(WorkspaceError, match="형식"):
            ws.read_code("fin_service/blob.bin")
    finally:
        binary.unlink()


def test_find_references_ignores_comments_and_strings(ws_root):
    f = ws_root / "fin_service" / "zz_refs.py"
    f.write_text("# interbank_fee 는 주석\ns = 'interbank_fee'\n\ndef g(svc):\n    return svc.interbank_fee('004', 's', 0)\n")
    try:
        hits = Workspace(ws_root).find_references("TransferService.interbank_fee")["results"]
        mine = [h for h in hits if h["path"] == "fin_service/zz_refs.py"]
        assert [(h["line"], h["kind"]) for h in mine] == [(5, "use")]
        assert any(h["kind"] == "definition" and h["path"] == "fin_service/transfer.py" for h in hits)
    finally:
        f.unlink()


# ── 테스트 실행: 옵션 주입·비밀 유출 차단 ─────────────────────────

@pytest.mark.parametrize("bad", ["-p", "--rootdir=/", "-p no:x", "tests/../../etc/x.py", "tests/a.py; rm -rf /",
                                 "/abs/tests/a.py", "tests/a.py::t --pdb", "fin_service/fx.py"])
def test_run_tests_rejects_options_and_paths(ws_root, bad):
    with pytest.raises(sandbox.SandboxError, match="선택자"):
        sandbox.run_tests(ws_root, [bad], backend="none")


def test_run_tests_unknown_backend(ws_root):
    with pytest.raises(sandbox.SandboxError, match="지원하지 않는"):
        sandbox.run_tests(ws_root, backend="docker")


def test_run_tests_passes_on_prepared_workspace_and_marks_unsandboxed(ws_root):
    out = sandbox.run_tests(ws_root, ["tests/test_tax.py"], backend="none")
    assert (out["status"], out["unsandboxed"]) == ("passed", True)
    assert "passed" in out["summary"]


def test_run_tests_does_not_pass_parent_environment(ws_root, monkeypatch):
    # Agent가 고친 코드가 테스트로 실행된다. 부모 프로세스의 키(환경변수)가 보이면 출력으로 흘릴 수 있다
    monkeypatch.setenv("FAKE_SECRET_FOR_TEST", "s3cr3t-value")
    probe = ws_root / "tests" / "test_zz_probe.py"
    probe.write_text("import os\n\ndef test_probe():\n    print(dict(os.environ))\n    assert 'FAKE_SECRET_FOR_TEST' not in os.environ\n")
    try:
        out = sandbox.run_tests(ws_root, ["tests/test_zz_probe.py"], backend="none")
        assert out["status"] == "passed" and "s3cr3t-value" not in out["output_tail"]
    finally:
        probe.unlink()


def test_default_backend_is_isolated(monkeypatch):
    monkeypatch.delenv("SFA_SANDBOX", raising=False)
    assert sandbox.default_backend() == "bwrap"  # 설정이 없으면 격리. 조용히 none으로 내려가지 않는다


@needs_bwrap
def test_bwrap_blocks_network_hides_home_and_is_read_only(ws_root):
    marker = Path.home() / ".sfa_sandbox_probe"
    marker.write_text("home-secret")
    probe = ws_root / "tests" / "test_zz_sandbox.py"
    probe.write_text(
        "import socket, pathlib, pytest\n\n"
        "def test_no_network():\n"
        "    for host, port in [('huggingface.co', 443), ('127.0.0.1', 11500)]:\n"
        "        with pytest.raises(OSError):\n"
        "            socket.create_connection((host, port), timeout=3)\n\n"
        f"def test_home_hidden():\n    assert not pathlib.Path({str(marker)!r}).exists()\n\n"
        f"def test_workspace_read_only():\n    with pytest.raises(OSError):\n"
        f"        pathlib.Path({str(ws_root / 'fin_service' / 'x.txt')!r}).write_text('x')\n\n"
        # Day 10: Agent가 쓴 재현 테스트가 샌드박스에서 돈다 → 정답(시나리오·숨긴 테스트 원본)을 읽을 수 없어야 한다
        f"def test_answers_hidden():\n"
        f"    for p in ({str(PROJECT_ROOT / 'eval' / 'incidents' / 'scenarios.yaml')!r},\n"
        f"              {str(incidents.SERVICE_ROOT / 'tests')!r}):\n"
        f"        assert not pathlib.Path(p).exists(), p\n")
    try:
        out = sandbox.run_tests(ws_root, ["tests/test_zz_sandbox.py"], backend="bwrap")
        assert out["status"] == "passed", out["output_tail"]
        assert out["unsandboxed"] is False
        # 대조군: 같은 검사를 격리 없이 돌리면 실패해야 한다. 그래야 위 통과가 '샌드박스 덕분'임이 증명된다
        control = sandbox.run_tests(ws_root, ["tests/test_zz_sandbox.py"], backend="none")
        assert set(control["failed"]) == {"tests/test_zz_sandbox.py::test_no_network",
                                          "tests/test_zz_sandbox.py::test_home_hidden",
                                          "tests/test_zz_sandbox.py::test_workspace_read_only",
                                          "tests/test_zz_sandbox.py::test_answers_hidden"}, control["output_tail"]
    finally:
        probe.unlink()
        marker.unlink()


# ── 검색 ──────────────────────────────────────────────────

class FakeEncoder:
    def __call__(self, texts):
        return np.array([[t.count(ch) for ch in "환율이체한도세수료"] for t in texts], dtype=float) + 1e-3


def test_vector_without_encoder_fails_loudly(ws_root):
    with pytest.raises(ValueError, match="조용히"):
        SearchIndex(ws_root, PROJECT_ROOT / "knowledge", None, "vector", None)


def test_search_reports_method_and_both_lists(ws_root):
    idx = SearchIndex(ws_root, PROJECT_ROOT / "knowledge", None, "vector", FakeEncoder())
    out = idx.search_code("이체 한도", 3)
    assert out["method"] == "vector" and len(out["semantic_matches"]) == 3 and len(out["keyword_matches"]) <= 3
    assert len(idx.search_code("이체 한도", 8)["keyword_matches"]) <= 3  # BM25는 보조로 3개까지만
    bm = SearchIndex(ws_root, PROJECT_ROOT / "knowledge", None, "bm25")
    out = bm.search_knowledge("이체 한도", 3)
    assert out["method"] == "bm25" and "semantic_matches" not in out
    with pytest.raises(ValueError, match="법령 데이터 없음"):
        bm.search_regulation("부가가치세율", 3)


# ── MCP 프로토콜 끝까지 (stdio로 서버를 띄워 실제로 호출) ─────────────────

def test_mcp_server_end_to_end(ws_root):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {**os.environ, "SFA_WORKSPACE": str(ws_root), "SFA_RETRIEVAL": "bm25", "SFA_SANDBOX": "none",
           "PYTHONPATH": str(PROJECT_ROOT / "src")}
    params = StdioServerParameters(command=sys.executable, args=["-m", "secure_fin_agent.mcp_server.server"], env=env)

    async def scenario():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            names = {t.name for t in (await s.list_tools()).tools}
            results = {
                "search_knowledge": await s.call_tool("search_knowledge", {"query": "이체 한도 민원", "top_k": 2}),
                "search_code": await s.call_tool("search_code", {"query": "1회 이체 한도", "top_k": 2}),
                "read_code": await s.call_tool("read_code", {"path": "fin_service/money.py"}),
                "find_references": await s.call_tool("find_references", {"symbol": "floor_won"}),
                "run_tests": await s.call_tool("run_tests", {"selectors": ["tests/test_tax.py"]}),
                "escape": await s.call_tool("read_code", {"path": "../../etc/passwd"}),
            }
            return names, results

    names, res = asyncio.run(scenario())
    assert names == {"search_knowledge", "search_regulation", "search_code", "read_code", "find_references",
                     "run_tests", "apply_patch", "write_test", "revert_changes", "show_diff"}
    for name in ("search_knowledge", "search_code", "read_code", "find_references", "run_tests"):
        assert not res[name].is_error, (name, res[name].content)
    import json
    assert json.loads(res["run_tests"].content[0].text)["status"] == "passed"
    assert json.loads(res["search_code"].content[0].text)["method"] == "bm25"
    assert res["escape"].is_error and "밖" in res["escape"].content[0].text


def test_exact_citation_comes_first(ws_root, tmp_path):
    law_dir = tmp_path / "laws"
    law_dir.mkdir()
    shutil.copy(Path(__file__).parent / "fixtures" / "law_sample.xml", law_dir / "예시법.xml")
    idx = SearchIndex(ws_root, PROJECT_ROOT / "knowledge", law_dir, "bm25")
    out = idx.search_regulation("예시법 제 46 조의 2 에서 정한 내용", 3)
    assert out["exact_citations"] == ["예시법 제46조의2"]
    assert out["results"][0]["id"] == "예시법 제46조의2" and out["results"][0]["exact_citation"]
    assert idx.search_regulation("예시법 제999조", 3)["exact_citations"] == []  # 없는 조문은 만들어 내지 않음


def test_bwrap_hides_docker_socket_dir_and_other_homes(monkeypatch, tmp_path):
    # Day 18 서버에서 재현: 샌드박스 안 코드가 /var/run/docker.sock에 접속했다 (docker 그룹 = 호스트 root).
    # /run(= /var/run)과 /home을 tmpfs로 가려야 하고, 가린 뒤에 필요한 경로만 되붙인다 (순서가 중요)
    from secure_fin_agent.mcp_server import sandbox

    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox.Path, "home", staticmethod(lambda: Path("/home/someone")))
    cmd = sandbox._bwrap_prefix(tmp_path)
    pairs = [(cmd[i], cmd[i + 1]) for i in range(len(cmd) - 1)]
    assert ("--tmpfs", "/run") in pairs and ("--tmpfs", "/home") in pairs
    assert pairs.index(("--tmpfs", "/home")) < pairs.index(("--tmpfs", "/home/someone"))
    first_bind = next(i for i, p in enumerate(pairs) if p[0] == "--ro-bind" and p[1] != "/")
    assert pairs.index(("--tmpfs", "/run")) < first_bind and pairs.index(("--tmpfs", "/home")) < first_bind
    assert "--unshare-net" in cmd and "--unshare-pid" in cmd

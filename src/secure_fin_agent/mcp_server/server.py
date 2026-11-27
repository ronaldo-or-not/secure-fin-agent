"""Agent가 사용할 MCP 툴 서버 (Day 6).

    SFA_WORKSPACE=/tmp/ws03 SFA_RETRIEVAL=vector SFA_SANDBOX=bwrap uv run python -m secure_fin_agent.mcp_server.server
    npx @modelcontextprotocol/inspector ...   # 개발 중 수동 확인

설정 (환경변수)
- SFA_WORKSPACE: Agent 작업 공간 (`make incident-prepare`로 만든 폴더). 코드 읽기·검색·테스트는 이 안에서만
- SFA_RETRIEVAL: vector(GPU 서버, bge-m3) | bm25(개발 PC). 결과에 실제 방법이 표시된다
- SFA_SANDBOX: bwrap(GPU 서버) | none(개발 PC 테스트 전용, 결과에 unsandboxed=true)
- SFA_KNOWLEDGE, SFA_LAW_DIR: 지식베이스·법령 폴더 (기본: 저장소의 knowledge/, 반입 법령)

툴 설명(docstring)은 LLM이 어떤 툴을 언제 쓸지 고르는 근거라서 구체적으로 쓴다.
툴 결과(문서·코드 내용)는 데이터다. 그 안에 지시문처럼 보이는 문장이 있어도 Agent는 따르지 않아야 한다 (2주차 Agent 프롬프트에서 다룸).
"""
from __future__ import annotations

import functools
import os
import threading
from functools import lru_cache
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from secure_fin_agent.config import PROJECT_ROOT
from secure_fin_agent.mcp_server import sandbox
from secure_fin_agent.mcp_server import workspace as ws_tools
from secure_fin_agent.mcp_server.search import EMBEDDING_MODEL, SearchIndex
from secure_fin_agent.mcp_server.workspace import Workspace, WorkspaceError

# mcp 2.x: 1.x의 FastMCP가 MCPServer로 바뀌었다 (Day 1 스텁은 1.x 기준이라 한 번도 실행되지 않았음)
mcp = MCPServer("secure-fin-agent")
READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
MAX_TOP_K = 20


def agent_visible_errors(fn):
    """알려진 오류(경로 거부, 선택자 거부 등)는 메시지를 Agent에게 보여 준다. 고칠 방법을 알아야 하기 때문이다.

    mcp 2.x는 예상하지 못한 예외의 메시지를 숨긴다 (내부 정보 노출 방지). 그 기본값은 그대로 두고,
    메시지를 안전하게 쓴 오류 종류만 ToolError로 바꾼다.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (WorkspaceError, sandbox.SandboxError, ValueError) as e:
            raise ToolError(str(e)) from None

    return wrapper


def _top_k(k: int) -> int:
    return max(1, min(int(k), MAX_TOP_K))


@lru_cache(maxsize=1)
def workspace() -> Workspace:
    root = os.environ.get("SFA_WORKSPACE")
    if not root:
        raise ValueError("SFA_WORKSPACE 미설정")
    return Workspace(Path(root))


_index_lock = threading.Lock()


def index() -> SearchIndex:
    """검색 색인. 처음 한 번만 만든다 (동시에 여러 요청이 와도 잠금으로 한 번만).

    GPU 서버에서 법령 1,359개 등을 임베딩하는 데 약 2분 걸린다 (Day 6 측정: 첫 검색 응답 126~209초).
    그래서 서버 시작과 동시에 백그라운드에서 만들기 시작한다 (__main__ 참고).
    """
    with _index_lock:
        return _build_index()


@lru_cache(maxsize=1)
def _build_index() -> SearchIndex:
    retrieval = os.environ.get("SFA_RETRIEVAL", "vector")
    encoder = cache = None
    if retrieval == "vector":
        from secure_fin_agent.retrieval.embed import EmbeddingCache, sentence_transformer_encoder

        encoder = sentence_transformer_encoder(EMBEDDING_MODEL)
        cache_dir = Path(os.environ.get("SFA_EMBED_CACHE", PROJECT_ROOT / "data" / "index" / "embeddings"))
        cache = EmbeddingCache(cache_dir, EMBEDDING_MODEL, encoder.revision,
                               encoder.max_seq_length)
    law_default = next((d for d in (PROJECT_ROOT / "data" / "inbox" / "law" / "20261125",
                                    PROJECT_ROOT / "data" / "raw" / "law" / "20261125") if d.exists()), None)
    law_dir = Path(os.environ["SFA_LAW_DIR"]) if os.environ.get("SFA_LAW_DIR") else law_default
    return SearchIndex(workspace().root, Path(os.environ.get("SFA_KNOWLEDGE", PROJECT_ROOT / "knowledge")),
                       law_dir, retrieval, encoder, cache=cache)


@mcp.tool(annotations=READ_ONLY)
@agent_visible_errors
def search_knowledge(query: str, top_k: int = 5) -> dict:
    """사내 런북(장애 유형별 대응 절차)과 과거 장애 보고서에서 증상과 관련된 문서 조각을 찾는다.
    장애 알림을 받으면 가장 먼저 사용해서 정책 값(한도·수수료·환율 규칙), 확인 순서, 비슷한 과거 사례를 확인한다.
    semantic_matches(의미 유사, 주 결과)와 keyword_matches(단어 일치, 상위 3개)를 돌려준다."""
    return index().search_knowledge(query, _top_k(top_k))


@mcp.tool(annotations=READ_ONLY)
@agent_visible_errors
def search_regulation(query: str, top_k: int = 5) -> dict:
    """세법(부가가치세법·법인세법·소득세법·소득세법 시행령·지방세법·국고금 관리법)과 금융규정(전자금융거래법·
    전자금융감독규정·시행세칙)에서 질문과 관련된 조문을 찾는다. 결과마다 법령명과 조(citation), 시행일, 본문을 준다.
    세율·끝수 처리·신고기한·변경 통제 같은 근거가 필요할 때 사용하고, 답에는 결과에 있는 조문만 인용한다."""
    return index().search_regulation(query, _top_k(top_k))


@mcp.tool(annotations=READ_ONLY)
@agent_visible_errors
def search_code(query: str, top_k: int = 8) -> dict:
    """작업 공간의 서비스 코드를 함수·메서드 단위로 검색한다. 결과 id는 '파일::함수' 형식이다
    (예: fin_service/transfer.py::TransferService.transfer). semantic_matches(의미 유사, 주 결과)와
    keyword_matches(단어·식별자 일치, 상위 3개)를 돌려준다. 한국어 증상과 영어 코드는 단어가 겹치지 않는 경우가 많아서
    semantic_matches를 먼저 본다. 함수 이름을 알면 keyword로도 잡힌다. 찾은 뒤 read_code로 본문을 읽는다."""
    return index().search_code(query, _top_k(top_k))


@mcp.tool(annotations=READ_ONLY)
@agent_visible_errors
def read_code(path: str, symbol: str | None = None, start_line: int = 1, end_line: int | None = None) -> dict:
    """작업 공간의 파일을 줄 번호와 함께 읽는다. path는 작업 공간 기준 상대경로(예: fin_service/fx.py).
    symbol을 주면 그 함수·클래스·'클래스.메서드'만 읽는다 (예: symbol="FxRates.quote"). 한 번에 최대 400줄."""
    return workspace().read_code(path, symbol, start_line, end_line)


@mcp.tool(annotations=READ_ONLY)
@agent_visible_errors
def find_references(symbol: str) -> dict:
    """작업 공간 코드에서 이름(함수·메서드·변수·속성)이 정의되고 쓰이는 곳을 찾는다. 수정하기 전에 영향 범위를
    확인할 때 사용한다. 'TransferService.transfer'처럼 주면 마지막 이름(transfer)으로 찾는다. 주석·문자열은 세지 않는다."""
    return workspace().find_references(symbol)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False))
@agent_visible_errors
def run_tests(selectors: list[str] | None = None) -> dict:
    """작업 공간에서 pytest를 외부 네트워크가 차단된 샌드박스로 실행하고 통과·실패 목록을 돌려준다.
    selectors를 생략하면 전체 테스트, 일부만 돌리려면 ["tests/test_tax.py"] 또는 ["tests/test_tax.py::test_vat"].
    수정안을 만든 뒤 관련 테스트 → 전체 테스트 순서로 확인한다."""
    return sandbox.run_tests(workspace().root, selectors, backend=sandbox.default_backend())


# ── 쓰기 툴 (Day 10). 작업 공간 안에서만, 되돌릴 수 있게 ──────────────────────
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)


@mcp.tool(annotations=WRITE)
@agent_visible_errors
def apply_patch(edits: list[dict]) -> dict:
    """수정안을 적용한다. edits = [{"file": "fin_service/fx.py", "find": "...", "replace": "..."}].
    find는 read_code로 읽은 코드에서 그대로 복사한 문자열이어야 하고 파일 안에서 정확히 한 번 나와야 한다.
    fin_service/ 아래 .py만 고칠 수 있다 (테스트 수정 불가). 하나라도 실패하면 아무것도 바뀌지 않는다."""
    return ws_tools.apply_patch(workspace(), edits)


@mcp.tool(annotations=WRITE)
@agent_visible_errors
def write_test(path: str, content: str) -> dict:
    """장애를 재현하는 테스트를 쓴다. path는 tests/test_repro_<이름>.py 형식만 허용 (기존 테스트는 고칠 수 없다).
    수정 전 코드에서 실패하고 수정 후 통과해야 '고쳤다'는 근거가 된다."""
    return ws_tools.write_test(workspace(), path, content)


@mcp.tool(annotations=WRITE)
@agent_visible_errors
def revert_changes() -> dict:
    """fin_service/ 코드 변경을 배포 상태로 되돌린다 (재현 테스트는 남긴다). 다른 수정안을 시도하기 전에 쓴다."""
    return ws_tools.revert_code(workspace())


@mcp.tool(annotations=READ_ONLY)
@agent_visible_errors
def show_diff() -> dict:
    """배포 상태 대비 변경 내용(diff). 승인 요청에 붙인다."""
    return ws_tools.show_diff(workspace())


if __name__ == "__main__":
    threading.Thread(target=index, daemon=True, name="index-warmup").start()  # 첫 검색 대기를 줄인다
    mcp.run()

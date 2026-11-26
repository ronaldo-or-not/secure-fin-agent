"""Agent가 사용할 MCP 툴 서버. (Day 6 구현 예정, 지금은 툴 이름과 설명만 정의)

    uv run python -m secure_fin_agent.mcp_server.server
    npx @modelcontextprotocol/inspector uv run python -m secure_fin_agent.mcp_server.server   # 개발 중 테스트

툴 설명(docstring)은 LLM이 어떤 툴을 언제 쓸지 고르는 근거가 되므로 구체적으로 쓴다.
"""
from __future__ import annotations

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("secure-fin-agent")


@mcp.tool()
def search_regulation(query: str, top_k: int = 8) -> list[dict]:
    """세법(법인세법·부가가치세법·소득세법)과 금융규정(전자금융거래법·전자금융감독규정)에서
    질문과 관련된 조문을 찾는다. 결과마다 법령명, 조·항, 시행일, 본문을 포함한다.
    법 해석·세율·요건·의무 같은 질문에 먼저 사용한다."""
    raise NotImplementedError("Day 6")


@mcp.tool()
def get_article(law_name: str, article: str) -> dict:
    """특정 조문 전체(모든 항·호)와 그 조문이 참조하는 다른 조문을 가져온다.
    예: law_name="법인세법", article="제55조". 검색 결과의 조문을 자세히 확인할 때 사용한다."""
    raise NotImplementedError("Day 6")


@mcp.tool()
def search_knowledge(query: str, top_k: int = 5) -> list[dict]:
    """사내 런북과 과거 장애 보고서에서 증상과 관련된 문서 조각을 찾는다. 결과마다 문서 ID, 제목, 본문 조각을 포함한다.
    장애 알림을 받으면 먼저 사용한다."""
    raise NotImplementedError("Day 6")


@mcp.tool()
def read_code(path: str, start_line: int = 1, end_line: int | None = None) -> str:
    """작업 공간의 서비스 코드 파일을 읽는다. 경로는 작업 공간 기준 상대경로만 허용한다."""
    raise NotImplementedError("Day 6")


@mcp.tool()
def run_tests(selector: str | None = None) -> dict:
    """작업 공간에서 테스트를 실행하고 통과·실패 목록을 돌려준다. selector로 일부만 실행할 수 있다.
    네트워크가 차단된 샌드박스에서 돈다."""
    raise NotImplementedError("Day 6")


if __name__ == "__main__":
    mcp.run()

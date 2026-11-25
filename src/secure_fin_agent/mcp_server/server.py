"""Agent가 사용할 MCP 툴 서버. (Day 6)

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
def get_financials(stock_code: str, year: int, account: str | None = None) -> dict:
    """DART 사업보고서 기준 재무제표 값을 조회한다. 예: stock_code="105560", year=2024,
    account="당기순이익". account를 생략하면 주요 계정 전체를 돌려준다. 금액 단위는 원."""
    raise NotImplementedError("Day 6")


@mcp.tool()
def get_macro_series(series_id: str, start: str, end: str) -> list[dict]:
    """FRED 거시지표 시계열을 조회한다. series_id: DFF(미국 기준금리), DGS10(미국채 10년),
    DEXKOUS(원/달러 환율), CPIAUCSL(미국 CPI). 날짜는 YYYY-MM-DD."""
    raise NotImplementedError("Day 6")


if __name__ == "__main__":
    mcp.run()

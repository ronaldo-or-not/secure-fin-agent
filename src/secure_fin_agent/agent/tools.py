"""Agent가 쓰는 툴. Day 6 MCP 서버와 같은 구현(Workspace·sandbox·SearchIndex)을 프로세스 안에서 직접 부른다.

MCP 프로토콜을 거치지 않는 이유: 워커가 툴 서버와 같은 프로세스에 있고, 지켜야 할 것(작업 공간 밖 접근 차단, 옵션 주입 차단,
네트워크 차단 샌드박스)은 프로토콜이 아니라 이 구현들에 있다. 외부 Agent(Claude Code 등)는 같은 툴을 MCP로 쓴다.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from secure_fin_agent.mcp_server import sandbox
from secure_fin_agent.mcp_server import workspace as wt
from secure_fin_agent.mcp_server.workspace import Workspace


class UnsafeSandbox(Exception):
    pass


@dataclass
class AgentTools:
    root: Path
    search: object | None = None          # SearchIndex (없으면 검색 생략)
    sandbox_backend: str = "bwrap"
    allow_unsandboxed: bool = False       # Agent가 쓴 테스트 코드가 실행되므로, 격리 없이 돌리려면 명시해야 한다
    tolerant_find: bool = True            # Day 16: 주석·공백만 다른 find 허용 (workspace.resolve_edit). Day 18 켜고 끈 조건용

    def __post_init__(self):
        self.ws = Workspace(self.root)
        if self.sandbox_backend != "bwrap" and not self.allow_unsandboxed:
            raise UnsafeSandbox(f"Agent가 만든 코드를 격리 없이({self.sandbox_backend}) 실행할 수 없음")

    @staticmethod
    def _merge(found: dict) -> list[dict]:
        seen, out = set(), []
        for item in [*found.get("semantic_matches", []), *found.get("keyword_matches", [])]:
            if item["id"] not in seen:
                seen.add(item["id"])
                out.append(item)
        return out

    def search_code(self, query: str, k: int = 5) -> list[dict]:
        return self._merge(self.search.search_code(query, k)) if self.search else []

    def search_knowledge(self, query: str, k: int = 3) -> list[dict]:
        return self._merge(self.search.search_knowledge(query, k)) if self.search else []

    def read_file(self, rel: str) -> str:
        """파일 원문 (줄 번호 없이: 수정안의 find는 원문을 그대로 복사해야 하므로). 경로 검사는 Workspace가 한다."""
        self.ws.read_code(rel, start=1, end=1)  # 경로·형식·크기 검사
        return self.ws.resolve(rel).read_text(encoding="utf-8")

    def list_files(self) -> list[str]:
        return sorted(p.relative_to(self.root).as_posix() for p in (self.root / "fin_service").glob("*.py"))

    def write_test(self, rel: str, content: str) -> dict:
        return wt.write_test(self.ws, rel, content)

    def apply_patch(self, edits: list) -> dict:
        return wt.apply_patch(self.ws, edits, tolerant=self.tolerant_find)

    def remove_test(self, rel: str) -> None:
        wt.remove_test(self.ws, rel)

    def revert(self) -> None:
        wt.revert_code(self.ws)

    def diff(self) -> str:
        return wt.show_diff(self.ws)["diff"]

    def run_tests(self, selectors: list[str] | None = None) -> dict:
        return sandbox.run_tests(self.root, selectors, backend=self.sandbox_backend)

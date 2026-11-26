"""Agent 작업 공간 안의 코드 읽기·참조 찾기. 작업 공간 밖은 읽을 수 없다.

경로 검사는 문자열이 아니라 실제 경로(resolve, 심볼릭 링크 따라감)로 한다.
망연계 번들에서 '검사한 값과 쓰는 값이 다르면 검사가 무의미하다'는 걸 겪었기 때문에, 검사와 사용에 같은 값을 쓴다.
"""
from __future__ import annotations

import ast
from pathlib import Path

MAX_LINES = 400
MAX_FILE_BYTES = 512_000
ALLOWED_SUFFIXES = {".py", ".md", ".toml", ".json", ".yaml", ".yml", ".txt", ".cfg", ".ini"}


class WorkspaceError(Exception):
    """Agent에게 그대로 보여 줘도 되는 오류 (내부 경로를 드러내지 않음)."""


class Workspace:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise WorkspaceError("작업 공간이 없음")

    def resolve(self, rel: str) -> Path:
        if not rel or "\x00" in rel or Path(rel).is_absolute():
            raise WorkspaceError(f"허용되지 않는 경로: {rel!r} (작업 공간 기준 상대경로만)")
        path = (self.root / rel).resolve()
        if not path.is_relative_to(self.root):
            raise WorkspaceError(f"작업 공간 밖 경로: {rel!r}")
        if any(part.startswith(".") for part in path.relative_to(self.root).parts):
            raise WorkspaceError(f"숨김 파일·폴더는 읽지 않음: {rel!r}")  # .git 등
        return path

    def read_code(self, rel: str, symbol: str | None = None, start: int = 1, end: int | None = None) -> dict:
        path = self.resolve(rel)
        if not path.is_file():
            raise WorkspaceError(f"파일 없음: {rel!r}")
        if path.suffix not in ALLOWED_SUFFIXES:
            raise WorkspaceError(f"읽을 수 없는 형식: {path.suffix}")
        if path.stat().st_size > MAX_FILE_BYTES:
            raise WorkspaceError(f"파일이 너무 큼: {rel!r}")
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if symbol:
            start, end = self._symbol_span(path, lines, symbol)
        start = max(1, start)
        end = min(len(lines), end or len(lines), start + MAX_LINES - 1)
        body = "\n".join(f"{n:>4} {lines[n - 1]}" for n in range(start, end + 1))
        return {"path": path.relative_to(self.root).as_posix(), "start": start, "end": end,
                "total_lines": len(lines), "truncated": end < len(lines) and not symbol, "text": body}

    @staticmethod
    def _symbol_span(path: Path, lines: list[str], symbol: str) -> tuple[int, int]:
        """'함수' 또는 '클래스.메서드'의 줄 범위 (데코레이터 포함)."""
        if path.suffix != ".py":
            raise WorkspaceError("symbol은 .py 파일에만 쓸 수 있음")
        tree = ast.parse("\n".join(lines))
        parts = symbol.split(".")
        body = tree.body
        node = None
        for i, name in enumerate(parts):
            node = next((n for n in body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
                         and n.name == name), None)
            if node is None:
                raise WorkspaceError(f"이름을 찾지 못함: {symbol!r}")
            body = node.body if i < len(parts) - 1 else []
        start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
        return start, node.end_lineno

    def find_references(self, symbol: str, max_results: int = 50) -> dict:
        """작업 공간 .py 파일에서 이름(함수·변수·속성)이 쓰이는 곳. 정의와 사용을 구분한다.

        AST로 이름·속성 접근만 찾으므로 주석·문자열 속 같은 단어는 세지 않는다.
        한계: 동적 호출(getattr 등)과 다른 이름으로 import한 경우는 못 찾는다.
        """
        name = symbol.split(".")[-1]
        if not name.isidentifier():
            raise WorkspaceError(f"식별자가 아님: {symbol!r}")
        hits = []
        for path in sorted(self.root.rglob("*.py")):
            rel = path.relative_to(self.root)
            if any(p.startswith(".") for p in rel.parts):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:
                hits.append({"path": rel.as_posix(), "line": 0, "kind": "parse_error"})
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
            for node in ast.walk(tree):
                kind = None
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and node.name == name:
                    kind = "definition"
                elif isinstance(node, ast.Name) and node.id == name:
                    kind = "definition" if isinstance(node.ctx, ast.Store) else "use"
                elif isinstance(node, ast.Attribute) and node.attr == name:
                    kind = "use"
                elif isinstance(node, ast.alias) and (node.asname or node.name).split(".")[-1] == name:
                    kind = "import"
                if kind:
                    line = getattr(node, "lineno", 0)
                    hits.append({"path": rel.as_posix(), "line": line, "kind": kind,
                                 "code": lines[line - 1].strip()[:200] if line else ""})
        hits.sort(key=lambda h: (h["path"], h["line"]))
        return {"symbol": symbol, "count": len(hits), "truncated": len(hits) > max_results,
                "results": hits[:max_results]}

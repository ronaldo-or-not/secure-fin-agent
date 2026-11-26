"""[내부망] 파이썬 코드를 함수·메서드 단위 검색 청크로 나눈다 (AST 기반).

- 최상위 함수: `파일::함수`, 메서드: `파일::클래스.메서드`
- 함수·클래스가 아닌 최상위 문장(상수, 타입 별칭 등)은 파일마다 `파일::<module>` 청크 하나로 묶는다.
  예: `Won = Annotated[int, Field(gt=0, ...)]` 처럼 원인이 함수가 아닌 경우도 찾을 수 있어야 한다.
- 클래스 본문 중 메서드가 아닌 부분(필드 선언 등)은 `파일::클래스` 청크로 둔다.
- 청크 텍스트 맨 앞에 위치(파일·클래스·함수 이름)를 붙인다. 검색어가 이름과 맞을 때 잡히게 하기 위해서다.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from secure_fin_agent.schema import Chunk


def _segment(lines: list[str], node: ast.AST) -> str:
    start = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
    return "".join(lines[start - 1:node.end_lineno])


def chunk_python_file(path: Path, rel: str) -> list[Chunk]:
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines(keepends=True)
    tree = ast.parse(source)
    chunks: list[Chunk] = []
    module_parts: list[str] = []
    if (doc := ast.get_docstring(tree)) is not None:
        module_parts.append(doc)

    by_name: dict[str, int] = {}

    def add(name: str, text: str) -> None:
        # 같은 이름이 두 번 나오면(@property와 @x.setter 등) 하나의 청크로 합친다 (청크 id 중복 방지)
        if name in by_name:
            c = chunks[by_name[name]]
            chunks[by_name[name]] = c.model_copy(update={"text": c.text + "\n" + text})
            return
        by_name[name] = len(chunks)
        chunks.append(Chunk(chunk_id=f"{rel}::{name}", doc_id=rel, kind="code", title=f"{rel} {name}",
                            text=f"# {rel} :: {name}\n{text}"))

    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            add(node.name, _segment(lines, node))
        elif isinstance(node, ast.ClassDef):
            rest = []
            for item in node.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    add(f"{node.name}.{item.name}", _segment(lines, item))
                else:
                    rest.append(_segment(lines, item))
            # 클래스 머리: 데코레이터부터 본문 첫 문장 직전까지 (여러 줄 선언도 포함)
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            header = "".join(lines[start - 1:node.body[0].lineno - 1])
            add(node.name, header + "".join(rest))
        elif isinstance(node, ast.Expr) and isinstance(getattr(node, "value", None), ast.Constant) \
                and node is tree.body[0]:
            continue  # 모듈 docstring은 위에서 넣었다
        else:
            module_parts.append(_segment(lines, node))
    if module_parts:
        add("<module>", "\n".join(module_parts))
    return chunks


def chunk_package(root: Path, package: str = "fin_service") -> list[Chunk]:
    """root/package 아래 .py 파일 전부. chunk_id의 경로는 root 기준 (예: fin_service/fx.py::FxRates.quote)."""
    out = []
    for path in sorted((Path(root) / package).rglob("*.py")):
        out += chunk_python_file(path, path.relative_to(root).as_posix())
    return out


def chunk_id_for(rel_file: str, symbol: str, chunks: list[Chunk]) -> str:
    """원인 위치(파일, 이름)에 해당하는 청크 id.

    함수·메서드가 아니면 모듈 최상위에서 대입되는 이름(예: 타입 별칭 `Won = ...`)일 때만 모듈 청크로 보낸다.
    그 밖에는 KeyError. (처음에는 무엇이든 모듈 청크로 보내서, 정답 이름의 오타가 조용히 통과했다)
    """
    by_id = {c.chunk_id: c for c in chunks}
    if f"{rel_file}::{symbol}" in by_id:
        return f"{rel_file}::{symbol}"
    module = by_id.get(f"{rel_file}::<module>")
    if module is not None and "." not in symbol and re.search(rf"^{re.escape(symbol)}\s*[:=]", module.text, re.MULTILINE):
        return f"{rel_file}::<module>"
    raise KeyError(f"{rel_file}::{symbol}")

"""Agent 작업 공간 안의 코드 읽기·참조 찾기. 작업 공간 밖은 읽을 수 없다.

경로 검사는 문자열이 아니라 실제 경로(resolve, 심볼릭 링크 따라감)로 한다.
망연계 번들에서 '검사한 값과 쓰는 값이 다르면 검사가 무의미하다'는 걸 겪었기 때문에, 검사와 사용에 같은 값을 쓴다.
"""
from __future__ import annotations

import ast
import io
import re
import subprocess
import tokenize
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


# ── 쓰기 (Day 10). 작업 공간은 incidents.prepare가 만든 git 저장소다 ─────────────
REPRO_TEST = re.compile(r"^tests/test_repro_[a-z0-9_]{1,40}\.py$")
MAX_EDITS, MAX_TEST_BYTES = 10, 20_000


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def _closest_line(text: str, find: str) -> str:
    """find의 첫 줄과 가장 비슷한 실제 줄을 알려 준다 (띄어쓰기 하나 달라도 0번이 되므로).

    Day 10 PILOT: 모델이 주석의 '14자리'를 '14 자리'로 옮겨 적어 적용 실패 → 재시도에서도 같은 수정안을 냈다.
    자동으로 비슷한 줄에 적용하지는 않는다 (엉뚱한 곳을 고칠 수 있음). 사실만 알려 주고 다시 복사하게 한다.
    """
    import difflib

    first = next((ln for ln in find.splitlines() if ln.strip()), "").strip()
    lines = text.splitlines()
    squash = lambda x: "".join(x.split())  # 공백을 모두 지운 비교 (띄어쓰기만 다른 경우)

    def score(line: str) -> float:
        code = line.split("#")[0].strip()  # 주석이 길면 비율이 낮아지므로 코드 부분만으로도 비교
        if squash(first) and (squash(first) in squash(line) or squash(code) == squash(first.split("#")[0])):
            return 1.0
        return max(difflib.SequenceMatcher(None, first, line.strip()).ratio(),
                   difflib.SequenceMatcher(None, first, code).ratio() if code else 0.0)

    scored = sorted(((score(ln), n, ln) for n, ln in enumerate(lines, 1) if ln.strip()), reverse=True)
    if not first or not scored or scored[0][0] < 0.6:
        return ""
    _, n, line = scored[0]
    # repr로 보여 주면 역슬래시가 두 배로 보이고 모델이 그것을 복사한다 (Day 16 dev3: `\\d` → `\\\\d`). 실제 줄을 그대로 보여 준다
    return f"\n가장 비슷한 실제 줄 ({n}행): {line.strip()}\n주석은 빼고 코드 부분만 find에 넣으면 실수가 줄어든다"


def _split_comment(line: str) -> tuple[str, str]:
    """한 줄을 (코드, 주석)으로 나눈다. 문자열 안의 #은 주석이 아니다 (tokenize). 한 줄만으로 토큰화가 안 되면 주석 없음으로 본다."""
    try:
        for tok in tokenize.generate_tokens(io.StringIO(line).readline):
            if tok.type == tokenize.COMMENT:
                return line[:tok.start[1]].rstrip(), tok.string
    except (tokenize.TokenError, SyntaxError, ValueError):   # ValueError: 짝 없는 서로게이트 등 (검토 A2)
        pass
    return line.rstrip(), ""


def resolve_edit(text: str, find: str, replace: str, *, tolerant: bool = True) -> tuple[str, bool]:
    """find를 replace로 바꾼 전체 텍스트와 '정규화 일치 여부'를 돌려준다. 적용할 수 없으면 LookupError(나온 횟수).

    1) find가 정확히 한 번 나오면 그대로 바꾼다.
    2) 정확히 일치하는 곳이 없고 tolerant이면: 줄마다 주석과 앞뒤 공백을 뺀 코드가 연속한 줄 단위로 정확히 한 곳에서 일치할 때만
       그 줄들을 replace로 바꾼다. 첫 줄 들여쓰기는 달라도 되지만 줄 사이의 상대 들여쓰기는 같아야 한다. find와 replace에 같은 주석이 있으면 파일의 원래 주석으로 되돌린다 (주석을 옮겨 적다 바꾼 것을 퍼뜨리지 않음).
       코드가 한 글자라도 다르거나, 두 곳 이상이거나, find에 코드 줄이 없으면 거부한다.
    Day 10에는 "비슷한 줄에 자동 적용하지 않는다"로 정했다 (엉뚱한 곳을 고칠 수 있음). 2)는 비슷한 줄이 아니라 코드가 같은 줄만 받는다.
    Day 16: 탐색 실행에서 최종 수정안이 적용되지 않은 5건 중 3건이 주석 띄어쓰기만 달랐다.
    """
    count = text.count(find) if find else 0
    if count == 1:
        return text.replace(find, replace), False
    if count > 1 or not tolerant or not find:
        raise LookupError(count)
    flines = find.split("\n")
    while flines and not flines[-1].strip():
        flines.pop()
    while flines and not flines[0].strip():
        flines.pop(0)
    if not flines:
        raise LookupError(0)   # 공백뿐인 find (검토 A1: IndexError)
    fparts = [_split_comment(ln) for ln in flines]
    tlines = text.split("\n")
    tparts = [_split_comment(ln) for ln in tlines]
    indent = lambda ln: ln[:len(ln) - len(ln.lstrip())]

    def keys(parts: list[tuple[str, str]]) -> list[str] | None:
        # 첫 줄의 들여쓰기만 빼고 상대 들여쓰기는 남긴다 (return이 if 블록 밖으로 나오는 수정안을 같은 코드로 보지 않음).
        # 빈 줄은 빈 줄에만, 주석만 있는 줄은 주석만 있는 줄에만 맞춘다 (검토 A7: 빈 줄이 '# noqa' 같은 줄을 지움)
        base = indent(parts[0][0])
        out = []
        for code, comment in parts:
            if not code.strip():
                out.append("#" if comment else "")
            elif not code.startswith(base):
                return None
            else:
                out.append(" " + code[len(base):])
        return out

    fkeys = keys(fparts)
    if not fkeys or fkeys[0] in ("", "#"):
        raise LookupError(0)   # find 첫 줄이 주석·빈 줄이면 위치를 코드로 정할 수 없다
    n = len(fkeys)
    hits = [i for i in range(len(tlines) - n + 1) if keys(tparts[i:i + n]) == fkeys]
    if len(hits) != 1:
        raise LookupError(0)
    i = hits[0]
    # find와 replace에 같은 주석이 있으면 파일의 원래 주석으로 되돌린다. 토큰 단위로 줄 끝 주석만 바꾼다
    # (검토 A6: 문자열 치환은 문자열 리터럴 안의 '# tmp'나 '# 10'의 앞부분까지 바꿈)
    restore = {fc: tc for (_, fc), (_, tc) in zip(fparts, tparts[i:i + n]) if fc and fc != tc}
    new_lines = []
    for ln in replace.split("\n"):
        code, comment = _split_comment(ln)
        if comment in restore:
            original = restore[comment]
            if code.strip():
                ln = code + ("  " + original if original else "")
            else:
                ln = indent(ln) + original
        new_lines.append(ln)
    # find 첫 줄의 들여쓰기가 실제와 다르면 replace의 모든 줄을 같은 만큼 옮긴다 (상대 들여쓰기 유지, 검토 A4)
    f_ind, t_ind = indent(flines[0]), indent(tlines[i])
    if f_ind != t_ind:
        if t_ind.startswith(f_ind):
            extra = t_ind[len(f_ind):]
            new_lines = [extra + ln if ln.strip() else ln for ln in new_lines]
        else:
            cut = f_ind[len(t_ind):] if f_ind.startswith(t_ind) else None
            if cut is None or any(ln.strip() and not ln.startswith(cut) for ln in new_lines):
                raise LookupError(0)   # 들여쓰기 문자가 다르거나 옮길 수 없으면 거부
            new_lines = [ln[len(cut):] if ln.strip() else ln for ln in new_lines]
    if len(new_lines) > 1 and new_lines[-1] == "":
        new_lines.pop()   # 바꾸는 범위는 줄 끝 줄바꿈을 포함하지 않으므로 replace 끝의 줄바꿈 하나를 뺀다
    return "\n".join(tlines[:i] + new_lines + tlines[i + n:]), True


def apply_patch(ws: Workspace, edits: list, *, tolerant: bool = True) -> dict:
    """찾아 바꾸기 수정안을 fin_service/ 아래 .py에만 적용한다. 하나라도 실패하면 아무것도 바꾸지 않는다.

    find는 파일에서 정확히 한 번 나와야 한다 (애매한 수정 방지). 테스트 파일은 이 툴로 고칠 수 없다.
    """
    if not isinstance(edits, list) or not edits:
        raise WorkspaceError("수정안이 비어 있음")
    if len(edits) > MAX_EDITS:
        raise WorkspaceError(f"수정은 한 번에 {MAX_EDITS}곳까지")
    staged: dict[Path, str] = {}
    normalized: list[int] = []   # 주석·공백을 빼고 일치시킨 edit 번호 (결과에 남김)
    for i, e in enumerate(edits):
        if not isinstance(e, dict):
            raise WorkspaceError(f"edit{i}: 형식 오류")
        rel = str(e.get("file", ""))
        path = ws.resolve(rel)
        # 문자열 접두어가 아니라 정규화한 경로로 검사한다 (검토에서 재현: 'fin_service/../tests/test_tax.py'가 접두어 검사를 통과해
        # 기존 테스트 25개를 skip으로 바꾸는 수정안이 적용됐다)
        parts = path.relative_to(ws.root.resolve()).parts
        if len(parts) < 2 or parts[0] != "fin_service" or path.suffix != ".py":
            raise WorkspaceError(f"edit{i}: fin_service/ 아래 .py만 고칠 수 있음 ({rel!r})")
        if not path.is_file():
            raise WorkspaceError(f"edit{i}: 파일 없음 ({rel!r})")
        text = staged.get(path, path.read_text(encoding="utf-8"))
        find = str(e.get("find", ""))
        try:
            staged[path], fuzzy = resolve_edit(text, find, str(e.get("replace", "")), tolerant=tolerant)
        except LookupError as err:
            count = err.args[0]
            hint = _closest_line(text, find) if count == 0 else ""
            raise WorkspaceError(f"edit{i}: find 문자열이 {count}번 나옴 ({rel}). 정확히 한 번 나오는 부분을 그대로 복사할 것"
                                 + hint) from None
        if fuzzy:
            normalized.append(i)
    for path, text in staged.items():
        path.write_text(text, encoding="utf-8")
    return {"applied": len(edits), "files": sorted({p.relative_to(ws.root).as_posix() for p in staged}),
            "normalized": normalized}


def write_test(ws: Workspace, rel: str, content: str) -> dict:
    """재현 테스트를 쓴다. tests/test_repro_*.py 만 허용 (기존 테스트는 고치거나 지울 수 없다)."""
    if not REPRO_TEST.fullmatch(rel or ""):  # match + '$'는 끝의 줄바꿈을 허용한다 (검토에서 재현)
        raise WorkspaceError(f"재현 테스트는 tests/test_repro_<이름>.py 만 쓸 수 있음 ({rel!r})")
    if len(content.encode()) > MAX_TEST_BYTES:
        raise WorkspaceError("테스트 파일이 너무 큼")
    path = ws.resolve(rel)
    path.write_text(content, encoding="utf-8")
    return {"written": rel, "bytes": len(content.encode())}


def remove_test(ws: Workspace, rel: str) -> dict:
    """재현 테스트를 지운다 (write_test로 만든 이름만). 실행되지 않는 재현 테스트가 남아 전체 테스트를 깨지 않게."""
    if not REPRO_TEST.fullmatch(rel or ""):
        raise WorkspaceError(f"재현 테스트만 지울 수 있음 ({rel!r})")
    ws.resolve(rel).unlink(missing_ok=True)
    return {"removed": rel}


def revert_code(ws: Workspace) -> dict:
    """작업 공간 전체를 배포 상태(커밋)로 되돌린다. 재현 테스트(tests/test_repro_*.py)만 남긴다.

    fin_service만 되돌리면, 다른 경로로 들어간 변경(예: 테스트 수정)이 재시도·실패 뒤에도 남는다 (검토 지적).
    """
    _git(ws.root, "checkout", "--", ".")
    _git(ws.root, "clean", "-fdq", "-e", "tests/test_repro_*.py")
    return {"reverted": "all (재현 테스트 제외)"}


def show_diff(ws: Workspace) -> dict:
    """배포 상태 대비 변경 내용 (승인 요청에 붙일 diff). 새로 만든 재현 테스트도 포함."""
    _git(ws.root, "add", "-N", "--", "tests")  # 새 파일도 diff에 보이게 (스테이징은 하지 않음)
    diff = _git(ws.root, "diff", "--", "fin_service", "tests")
    return {"diff": diff[:20_000], "truncated": len(diff) > 20_000}  # 앞(fin_service 코드 변경)을 남긴다

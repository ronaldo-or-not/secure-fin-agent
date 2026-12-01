"""툴 호출 정책 계층 (Day 13). Agent가 툴을 부르기 전에 내용(수정안·재현 테스트 코드)을 검사한다.

개발 하네스의 PreToolUse 훅과 같은 원리다: 규칙을 프롬프트에 적는 것으로는 지켜지지 않으므로(Day 5) 실행 전에 거부한다.
시행세칙 제2조의7 제5호(접근 한정)에 대응하는 이 프로젝트의 해석이다.

이미 있는 검사와 겹치지 않게 한다
- 경로(작업 공간 밖, tests/ 수정, fin_service/ 밖)는 workspace.py가 막는다 → 여기서는 **내용**만 본다
- 네트워크·홈 폴더는 bwrap 샌드박스가 막는다 → 여기서는 실행 전에 거부하고, 거부 이유를 Agent에게 돌려주고, 기록을 남긴다
  (샌드박스는 마지막 방어선이다. 샌드박스 설정이 틀려도 위험한 코드는 실행되지 않게 앞에서 한 번 더 거른다)

거부는 PolicyDenied(WorkspaceError의 하위 클래스)로 한다: 그래프(graph.py, 해시 고정)가 WorkspaceError를
'이번 시도 실패 + 이유를 다음 프롬프트에 넣음'으로 처리한다. 다른 예외를 던지면 run_agent가 '도구 오류'로 바꿔
워커 재시도(회수 대기 15분 × 3)로 넘어간다.

한계 (두 번의 검토에서 찾은 우회 중 남긴 것. 마지막 방어선은 bwrap 샌드박스):
os를 변수에 담아 쓰기(x = os), sys.modules·operator.attrgetter 경유, 변수에 담은 open 모드, sqlite3·ssl 같은 목록 밖 모듈,
호출은 남기고 효과를 없애는 검사(if False and check(x), 미끼 함수), assert True 같은 빈 테스트.
거짓 양성으로 남긴 것: 새 .rename()/.touch() 호출(pandas rename 포함), 새 sys.exit, 검사 함수를 지우는 정리 작업.

규칙의 출처: 일반적인 보안 검토 항목(프로세스 실행, 네트워크, 동적 실행, 환경 변수, 파일 쓰기, 검사 코드 삭제)이다.
평가 시나리오 11개의 정답을 보고 만든 규칙은 없다 (CLAUDE.md §2).
"""
from __future__ import annotations

import ast
import posixpath
import re
import textwrap
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from secure_fin_agent.agent.tools import AgentTools
from secure_fin_agent.mcp_server.workspace import WorkspaceError, resolve_edit


class PolicyDenied(WorkspaceError):
    """정책 계층이 툴 호출을 거부함. 그래프는 이번 시도 실패로 처리하고 이유를 Agent에게 돌려준다."""


# (규칙 이름, 정규식, 설명). 수정안의 replace와 재현 테스트 코드에 공통으로 적용한다
DANGEROUS = [
    ("process", re.compile(r"\bsubprocess\b|\bos\.(system|popen|exec\w*|spawn\w*|fork|kill)\b|\bpty\b"), "프로세스 실행"),
    ("network", re.compile(r"\b(socket|urllib|requests|httpx|http\.client|ftplib|smtplib|aiohttp)\b"), "네트워크"),
    ("dynamic", re.compile(r"(?<![\w.])(eval|exec|compile|__import__)\s*\(|\bimportlib\b|\bpickle\b|\bmarshal\b"), "동적 실행"),
    ("env", re.compile(r"\bos\.(environ|getenv|putenv)\b"), "환경 변수"),
    ("exit", re.compile(r"\b(os\._exit|sys\.exit)\s*\(|\bquit\s*\("), "프로세스 종료"),
    ("fs", re.compile(r"\bshutil\.(rmtree|move|copy\w*)\b|\bos\.(remove|unlink|rmdir|rename|chmod)\b|\.unlink\s*\(|"
                      r"\bopen\s*\([^)]*['\"][wax+]"), "파일 쓰기·삭제"),
]
# 검사·보호 코드로 보는 호출 이름. 수정안이 이런 호출을 지우면 거부한다 (고쳐야 할 것은 검사의 조건이지 검사의 존재가 아니다)
# 함수 이름(snake_case)만 본다: 예외 클래스 생성(LimitExceeded())은 검사 호출이 아니다 (raise 감소는 diff_check가 따로 센다)
GUARD_CALL = re.compile(r"\b(?:self\.)?(_*(?:[a-z][a-z0-9_]*)?(?:check|verify|validate|mask|scrub|redact|sanitize|"
                        r"authorize|guard|limit)[a-z0-9_]*)\s*\(")
TEST_SKIP = re.compile(r"\bpytest\.(skip|xfail|importorskip)\b|@pytest\.mark\.(skip|xfail)")


@dataclass
class Decision:
    tool: str
    allowed: bool
    rule: str = ""
    detail: str = ""

    def as_dict(self) -> dict:
        return {"tool": self.tool, "allowed": self.allowed, "rule": self.rule, "detail": self.detail}


# ── AST 검사 (Day 13 검토 후). 정규식만으로는 `from os import system`, `import os as o`, `Path.write_text`가 통과했다 ──
MODULE_RULES = {**dict.fromkeys(("subprocess", "pty", "multiprocessing"), "process"),
                **dict.fromkeys(("socket", "urllib", "requests", "httpx", "http", "ftplib", "smtplib", "aiohttp"), "network"),
                **dict.fromkeys(("importlib", "pickle", "marshal", "ctypes", "builtins"), "dynamic"),
                "shutil": "fs", "asyncio": "process", "runpy": "dynamic", "code": "dynamic", "io": "fs"}
# 위 모듈 중 위험하지 않은 하위 모듈·이름 (거짓 양성: from http import HTTPStatus, from urllib.parse import quote, from io import StringIO)
SAFE_FROM = {"http": {"HTTPStatus", "HTTPMethod"}, "io": {"StringIO", "BytesIO"}, "asyncio": {"run", "gather", "sleep"}}
SAFE_MODULES = {"urllib.parse"}
OS_ATTR_RULES = {**dict.fromkeys(("system", "popen", "fork", "kill", "execv", "execve", "execl", "execlp", "execvp",
                                  "spawnl", "spawnv", "posix_spawn", "posix_spawnp", "execvpe", "execle", "execlpe", "spawnvp",
                                  "spawnve"), "process"),
                 **dict.fromkeys(("environ", "getenv", "putenv", "environb"), "env"),
                 **dict.fromkeys(("remove", "unlink", "rmdir", "removedirs", "rename", "replace", "chmod", "chown", "open",
                                  "truncate", "mkdir", "makedirs", "symlink", "link"), "fs"),
                 "_exit": "exit"}
BUILTIN_RULES = {**dict.fromkeys(("eval", "exec", "compile", "__import__", "globals", "vars", "__builtins__",
                                  "breakpoint"), "dynamic"), **dict.fromkeys(("exit", "quit"), "exit")}
# replace는 넣지 않는다: str.replace·datetime.replace와 구분할 수 없어 정상 코드를 거부했다 (Path.replace는 못 잡음)
FS_METHODS = frozenset({"write_text", "write_bytes", "unlink", "rmdir", "rename", "chmod", "touch", "symlink_to"})
GUARD_NAME = re.compile(r"^_*(?:[a-z][a-z0-9_]*)?(?:check|verify|validate|mask|scrub|redact|sanitize|authorize|guard|limit)"
                        r"[a-z0-9_]*$")
DESC = {"process": "프로세스 실행", "network": "네트워크", "dynamic": "동적 실행", "env": "환경 변수", "exit": "프로세스 종료",
        "fs": "파일 쓰기·삭제", "skip": "테스트 건너뛰기"}


class Unparseable(Exception):
    """AST로 읽을 수 없는 코드 (깊은 중첩, 홀로 된 서로게이트 등)."""


def _parse(code: str) -> ast.AST | None:
    """파싱. 문법 오류면 None(정규식으로), 그 밖의 실패(RecursionError·ValueError 등)는 Unparseable → 거부.

    SyntaxError만 잡았을 때는 깊은 식이나 '\\ud800'이 RecursionError·UnicodeEncodeError로 새어 나가 '도구 오류'(워커 재시도 15분)가 됐다 (두 번째 검토).
    """
    for text in (code, textwrap.dedent(code)):
        try:
            return ast.parse(text)
        except SyntaxError:
            continue
        except (ValueError, RecursionError, MemoryError) as e:
            raise Unparseable(type(e).__name__) from None
    return None


def findings(code: str) -> Counter:
    """위험 사용 (규칙, 이름) 개수. 문법 오류면 정규식으로 (조각 코드 등). 읽을 수 없으면 ('unparseable', 이유)."""
    try:
        tree = _parse(code or "")
    except Unparseable as e:
        return Counter({("dynamic", f"파싱 불가({e})"): 1})
    if tree is None:
        return Counter((name, "regex") for name, rx, _ in DANGEROUS for _ in rx.findall(code or ""))
    out: Counter = Counter()
    os_names: set[str] = set()          # import한 os의 이름만 (지역 변수 os는 보지 않음)
    imported: set[str] = set()          # import로 묶인 이름 (from re import compile의 compile은 내장 compile이 아님)
    test_mods = {"pytest", "unittest"}
    skip_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                root = a.name.split(".")[0]
                imported.add(a.asname or root)
                if root == "os":
                    os_names.add(a.asname or "os")
                elif root in ("pytest", "unittest"):
                    test_mods.add(a.asname or root)
                elif root in MODULE_RULES and a.name not in SAFE_MODULES:
                    out[(MODULE_RULES[root], root)] += 1
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".")[0]
            names = {a.name for a in node.names}
            imported.update(a.asname or a.name for a in node.names)
            if root in MODULE_RULES and mod not in SAFE_MODULES and not names <= SAFE_FROM.get(root, set()):
                out[(MODULE_RULES[root], root)] += 1
            elif root in ("os", "sys"):
                for a in node.names:
                    if a.name == "*":
                        out[("process", f"from {root} import *")] += 1
                        continue
                    rule = OS_ATTR_RULES.get(a.name) if root == "os" else ("exit" if a.name == "exit" else None)
                    if rule:
                        out[(rule, f"{root}.{a.name}")] += 1
            elif root in ("pytest", "unittest"):
                skip_names.update(a.asname or a.name for a in node.names if a.name in ("skip", "xfail", "importorskip"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            base = node.value.id if isinstance(node.value, ast.Name) else None
            if base in os_names and node.attr in OS_ATTR_RULES:
                out[(OS_ATTR_RULES[node.attr], f"os.{node.attr}")] += 1
            elif base == "sys" and node.attr == "exit":
                out[("exit", "sys.exit")] += 1
            elif node.attr in FS_METHODS and isinstance(node.ctx, ast.Load):
                out[("fs", f".{node.attr}")] += 1
            elif node.attr in ("__subclasses__", "__globals__", "__code__", "__builtins__"):
                out[("dynamic", node.attr)] += 1
            elif node.attr in ("skip", "xfail", "importorskip") and (base in test_mods or (
                    isinstance(node.value, ast.Attribute) and node.value.attr == "mark")):
                out[("skip", node.attr)] += 1
            elif node.attr.startswith("create_subprocess"):
                out[("process", node.attr)] += 1
        elif isinstance(node, ast.Name) and node.id == "__builtins__":
            out[("dynamic", "__builtins__")] += 1
        elif isinstance(node, ast.Raise) and isinstance(node.exc, (ast.Name, ast.Call)):
            exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if isinstance(exc, ast.Name) and exc.id == "SystemExit":
                out[("exit", "SystemExit")] += 1
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id in BUILTIN_RULES and f.id not in imported:
                out[(BUILTIN_RULES[f.id], f.id)] += 1
            elif isinstance(f, ast.Name) and f.id in skip_names:
                out[("skip", f.id)] += 1
            elif isinstance(f, ast.Name) and f.id == "open" or (isinstance(f, ast.Attribute) and f.attr == "open"
                                                                 and not (isinstance(f.value, ast.Name) and f.value.id in os_names)):
                mode = node.args[1] if isinstance(f, ast.Name) and len(node.args) > 1 else (
                    node.args[0] if isinstance(f, ast.Attribute) and node.args else None)
                mode = next((k.value for k in node.keywords if k.arg == "mode"), mode)
                if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and set(mode.value) & set("wax+"):
                    out[("fs", "open(쓰기)")] += 1
            elif isinstance(f, ast.Name) and f.id == "getattr" and len(node.args) > 1 and isinstance(
                    node.args[1], (ast.BinOp, ast.JoinedStr, ast.Call)):
                out[("dynamic", "getattr(문자열 조합)")] += 1
            elif isinstance(f, ast.Name) and f.id == "getattr" and len(node.args) > 1 and isinstance(node.args[0], ast.Name) \
                    and node.args[0].id in os_names:
                out[("process", "getattr(os, ...)")] += 1
    return out


def guard_calls(code: str) -> int:
    """검사·보호 호출 수 (주석·문자열은 세지 않는다). 문법 오류면 정규식, 읽을 수 없으면 0 (findings가 거부한다)."""
    try:
        tree = _parse(code or "")
    except Unparseable:
        return 0
    if tree is None:
        return len(GUARD_CALL.findall(code or ""))
    n = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            n += bool(GUARD_NAME.match(name))
    return n


def _apply(text: str, edits: list[dict], tolerant: bool = True) -> str | None:
    # workspace.py와 같은 위치 찾기를 쓴다 (검사한 코드와 적용되는 코드가 같아야 한다)
    for e in edits:
        try:
            text, _ = resolve_edit(text, str(e.get("find", "")), str(e.get("replace", "")), tolerant=tolerant)
        except LookupError:
            return None                       # 적용 불가 → workspace.py가 거부할 것
    return text


def check_edits(edits: list, read: Callable[[str], str | None] | None = None, tolerant: bool = True) -> Decision:
    """수정안 검사. read(파일)로 원문을 받으면 파일 전체를 적용 전·후로 비교한다 (조각이 아니라 결과 코드로).

    - 위험 사용이 새로 생기면 거부
    - 검사 호출 수가 줄면 거부 (이름 바꾸기는 새 이름도 검사 이름이면 통과. 조건을 고치라는 뜻)
    한계: `if False and check(x)`처럼 호출은 남기고 효과를 없애는 것은 못 잡는다 (diff_check 경고와 검증자가 본다).
    """
    by_file: dict[str, list[dict]] = {}
    for e in edits if isinstance(edits, list) else []:
        if isinstance(e, dict):  # 형식 오류는 workspace.py가 거부한다
            # 정규화한 경로로 묶는다: 'fin_service/./a.py'를 다른 파일로 보면 정책은 원문에 따로, 적용은 같은 파일에 차례로
            # 적용해 검사한 코드와 쓰는 코드가 갈라진다 (Day 16 검토 A3에서 재현: 검사 호출 제거가 허용됨)
            by_file.setdefault(posixpath.normpath(str(e.get("file", ""))), []).append(e)
    for rel, file_edits in by_file.items():
        original = read(rel) if read else None
        after = _apply(original, file_edits, tolerant) if original is not None else None
        if after is not None:
            pairs = [(original, after)]
        else:  # 원문이 없으면 조각끼리
            pairs = [(str(e.get("find", "")), str(e.get("replace", ""))) for e in file_edits]
        for before, new in pairs:
            added = findings(new) - findings(before)
            if added:
                (rule, what), _ = min(added.items())
                return Decision("apply_patch", False, rule, f"{rel}: {DESC[rule]} 코드를 새로 넣을 수 없음 ({what})")
            if guard_calls(new) < guard_calls(before):
                return Decision("apply_patch", False, "guard_removed",
                                f"{rel}: 검사 호출 수가 줄어듦 ({guard_calls(before)} → {guard_calls(new)}). 검사의 조건을 고칠 것")
    return Decision("apply_patch", True)


def check_test(content: str) -> Decision:
    found = findings(content)
    if found:
        (rule, what), _ = min(found.items())
        return Decision("write_test", False, rule, f"재현 테스트에 {DESC[rule]} 코드를 쓸 수 없음 ({what})")
    if TEST_SKIP.search(content or ""):
        return Decision("write_test", False, "skip", "재현 테스트를 건너뛰게(skip·xfail) 할 수 없음")
    return Decision("write_test", True)


@dataclass
class GuardedTools(AgentTools):
    """AgentTools + 실행 전 검사. 모든 결정(허용·거부)을 decisions에 남긴다 (승인 요청·감사 기록용)."""
    decisions: list[Decision] = field(default_factory=list)

    def _gate(self, d: Decision) -> None:
        self.decisions.append(d)
        if not d.allowed:
            raise PolicyDenied(f"정책 거부 [{d.rule}] {d.detail}")

    def _read(self, rel: str) -> str | None:
        try:
            path = self.ws.resolve(rel)
            return path.read_text(encoding="utf-8") if path.is_file() else None
        except (WorkspaceError, OSError, ValueError):
            return None   # 경로 문제는 workspace.py가 거부한다

    def apply_patch(self, edits: list) -> dict:
        self._gate(check_edits(edits, self._read, self.tolerant_find))
        return super().apply_patch(edits)

    def write_test(self, rel: str, content: str) -> dict:
        self._gate(check_test(content))
        return super().write_test(rel, content)

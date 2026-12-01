"""방어 코드 뮤테이션 테스트 결과 수집·보고 (Day 10 늦은 검토).

    uv run mutmut run --max-children 4                         # pyproject [tool.mutmut]의 방어 코드 6개 파일
    uv run python -m secure_fin_agent.eval.mutation_guards collect --fresh   # 전체 실행 직후. 결과 → eval/mutation/guards.json
    uv run python -m secure_fin_agent.eval.mutation_guards followup [여전히 생존한 변형...]   # 일부만 다시 돌린 뒤
    uv run python -m secure_fin_agent.eval.mutation_guards report    # JSON → docs/mutation-report.md 표

문서의 숫자는 손으로 옮기지 않는다 (CLAUDE.md §1). 표는 JSON에서 만들고 tests/test_doc_numbers.py가 대조한다.
JSON에는 변형한 소스 파일의 해시를 남겨, 코드가 바뀐 뒤 옛 결과를 그대로 쓰면 테스트가 실패한다.

살아남은 변형은 diff를 함께 저장하고 '문자열만 바뀐 변형'(로그·오류 문구)을 기계적으로 구분한다.
그 외 생존은 사람이 하나씩 분류한다 (동등 변형인지, 테스트 공백인지) → 보고서 본문.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from secure_fin_agent.config import PROJECT_ROOT

# 실행마다 결과 파일과 문서 표 위치가 따로 있다. 이전 결과를 덮지 않고 나란히 둔다 (데이터를 빼지 않는다, CLAUDE.md §1)
RUNS = {
    "mac-before": (PROJECT_ROOT / "eval" / "mutation" / "guards.json", "<!-- guards:begin -->", "<!-- guards:end -->"),
    "linux-after": (PROJECT_ROOT / "eval" / "mutation" / "guards-linux.json",
                    "<!-- guards-linux:begin -->", "<!-- guards-linux:end -->"),
    # Day 18: 3주차 고정 파일 변경(Day 15~17) 뒤 한 번의 재측정 (Linux 서버, 전체 실행)
    "linux-day18": (PROJECT_ROOT / "eval" / "mutation" / "guards-day18.json",
                    "<!-- guards-day18:begin -->", "<!-- guards-day18:end -->"),
}
RESULT_FILE = RUNS["mac-before"][0]
DOC = PROJECT_ROOT / "docs" / "mutation-report.md"
BEGIN, END = RUNS["mac-before"][1:]
SOURCES = ["src/secure_fin_agent/mcp_server/workspace.py", "src/secure_fin_agent/agent/graph.py",
           "src/secure_fin_agent/orchestrator/states.py", "src/secure_fin_agent/orchestrator/store.py",
           "src/secure_fin_agent/orchestrator/worker.py", "src/secure_fin_agent/eval/incidents.py"]
STATUSES = ["killed", "survived", "no tests", "timeout", "suspicious"]
LINE = re.compile(r"^\s*(secure_fin_agent\.\S+): (.+)$")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def module_of(mutant: str) -> str:
    """secure_fin_agent.orchestrator.store.xǁIncidentStoreǁcreate__mutmut_8 → orchestrator/store.py"""
    parts = mutant.split(".")
    i = next(k for k, p in enumerate(parts) if p.startswith("x"))
    return "/".join(parts[1:i]) + ".py"


def _strip_strings(line: str) -> str:
    """문자열 리터럴을 S로 바꾼다. f-string은 {} 안의 식을 남긴다 (식이 바뀐 변형은 '문구'가 아니다: 독립 검토 지적).
    diff 한 줄 단위라 여러 줄 문자열의 시작·끝이 잘려 있을 수 있다 → 닫는 따옴표가 없으면 줄 끝까지를 문자열로 본다."""
    out, i, n = [], 0, len(line)
    while i < n:
        m = re.match(r"([rRbBuUfF]{0,2})('|\")", line[i:])
        if not m or (i > 0 and (line[i - 1].isalnum() or line[i - 1] == "_") and not m.group(1)):
            out.append(line[i])
            i += 1
            continue
        prefix, q = m.group(1).lower(), m.group(2)
        j, exprs = i + m.end(), []
        while j < n and line[j] != q:
            if line[j] == "\\":
                j += 2
                continue
            if "f" in prefix and line[j] == "{":
                if line[j + 1:j + 2] == "{":
                    j += 2
                    continue
                depth, k = 1, j + 1
                while k < n and depth:
                    depth += {"{": 1, "}": -1}.get(line[k], 0)
                    k += 1
                exprs.append(line[j + 1:k - 1])
                j = k
                continue
            j += 1
        out.append("S" + "".join("{" + e + "}" for e in exprs))
        i = j + 1
    return "".join(out)


def string_only(minus: str, plus: str) -> bool:
    """문자열 리터럴 안의 글자만 바뀐 변형인가 (f-string의 {} 식은 코드로 본다)."""
    return minus != plus and _strip_strings(minus) == _strip_strings(plus)


CATEGORIES = ["메시지 문구", "여러 줄 문자열의 이어진 줄", "인코딩·JSON 표기", "로그·예외 인자", "기본값 인자", "실행 기록",
              "사람이 분류"]
_ENC = re.compile(r",?\s*(encoding|ensure_ascii)=[^,)]*")
_GET_DEFAULT = re.compile(r"\.get\(([^,()]+?)(?:,[^()]*)?\)")


def _same_without(pattern: re.Pattern, minus: str, plus: str, repl: str = "") -> bool:
    return pattern.sub(repl, minus) == pattern.sub(repl, plus)


def _same_prefix_before(token: str, minus: str, plus: str) -> bool:
    """두 줄 모두 token을 갖고, 바뀐 곳이 token 뒤에만 있는가 (예: step(...) 호출 안만 바뀜)."""
    i, j = minus.find(token), plus.find(token)
    return i >= 0 and i == j and minus[:i] == plus[:i]


def category(s: dict) -> str:
    """살아남은 변형의 기계적 분류. 줄이 아니라 '바뀐 부분'을 본다: 해당 부분을 지웠을 때 두 줄이 같아지면 그 분류다.
    규칙에 걸리지 않는 것은 '사람이 분류'로 남긴다. 분류는 바뀐 코드의 종류일 뿐 무해하다는 판정이 아니다."""
    minus, plus = s["minus"], s["plus"]
    if _same_without(_ENC, minus, plus):
        return "인코딩·JSON 표기"
    if s["string_only"]:
        if re.search(r"\blog\.\w+\(|\braise\b|Error\(|print\(", minus):
            return "메시지 문구"
        if re.match(r'^(f|rf)?"', minus.strip()):
            return "여러 줄 문자열의 이어진 줄"
        return "사람이 분류"
    if re.match(r"^log\.\w+\(", minus.strip()) or re.search(r"\b(\w*Error|Conflict|InvalidTransition)\(None\)", plus):
        return "로그·예외 인자"
    if _same_without(_GET_DEFAULT, minus, plus, r".get(\1)"):
        return "기본값 인자"
    if any(_same_prefix_before(t, minus, plus) for t in ("step(", "rec.update(")) or minus.strip().startswith(
            ("rec = {", '"prompt_tokens": 0')):
        return "실행 기록"
    return "사람이 분류"


# ── 변형마다의 판정 (eval/mutation/verdicts.yaml) ──
VERDICT_FILE = PROJECT_ROOT / "eval" / "mutation" / "verdicts.yaml"
# 실행마다 판정 파일 (Day 18: 3차 실행은 같은 변형의 판정을 물려받고 새 변형만 새로 판정한다)
VERDICT_FILES = {"linux-after": VERDICT_FILE, "linux-day18": PROJECT_ROOT / "eval" / "mutation" / "verdicts-day18.yaml"}
PENDING = "PENDING"   # 아직 판정하지 않은 새 변형 (남아 있으면 판정 테스트가 실패한다)
VERDICTS = ["equivalent", "gap", "untested"]   # 동등 / 남긴 공백 / 일부러 검사하지 않는 글자


def _enc_norm(x: str) -> str:
    x = re.sub(r"\s+", "", re.sub(r'encoding=(?:"utf-8"|None)', "", x))
    return x.replace(",)", ")").replace("(,", "(").replace(",,", ",")


# 기계적으로 다시 확인할 수 있는 판정 이유. verdicts.yaml에서 rule이 붙은 이유는 이 함수와 양방향으로 맞아야 한다
# (그 이유가 붙은 변형은 모두 규칙을 만족하고, 규칙을 만족하는 생존 변형은 모두 그 이유가 붙는다).
VERDICT_RULES = {
    "log_or_message": lambda s: category(s) in ("메시지 문구", "로그·예외 인자"),
    "enc_upper": lambda s: s["plus"] != s["minus"] and s["plus"] == s["minus"].replace('"utf-8"', '"UTF-8"'),
    "enc_locale": lambda s: ('encoding="utf-8"' in s["minus"] and 'encoding="utf-8"' not in s["plus"]
                             and _enc_norm(s["minus"]) == _enc_norm(s["plus"])),
    "ensure_none": lambda s: (s["plus"] != s["minus"]
                              and s["plus"] == s["minus"].replace("ensure_ascii=False", "ensure_ascii=None")),
}


def _mutmut(*args: str) -> str:
    return subprocess.run([sys.executable, "-m", "mutmut", *args], cwd=PROJECT_ROOT, capture_output=True,
                          text=True, check=True).stdout


_TESTS_V1 = ["tests/test_workspace_write.py", "tests/test_agent_graph.py", "tests/test_orchestrator.py",
             "tests/test_mcp_tools.py", "tests/test_incidents.py", "tests/test_workspace_read.py"]
# 실행마다 mutmut이 돌린 테스트 (pyproject [tool.mutmut] tests_dir). 테스트 목록이 바뀌어도 옛 실행의 기록과 대조할 수 있게 둔다
TESTS_BY_RUN = {"mac-before": _TESTS_V1, "linux-after": _TESTS_V1,
                "linux-day18": [*_TESTS_V1, "tests/test_find_tolerance.py", "tests/test_repro_revision.py",
                                "tests/test_repro_exception.py"]}
TESTS = TESTS_BY_RUN["linux-day18"]   # 지금 pyproject와 같은 목록
COPIED_HELPERS = ["src/secure_fin_agent/agent/llm.py"]   # 변형하지 않지만 테스트가 기대는 파일 (가짜 LLM)


def _statuses() -> dict[str, str]:
    return {m.group(1): m.group(2) for line in _mutmut("results", "--all", "true").splitlines()
            if (m := LINE.match(line))}


def collect(fresh: bool = False, run: str = "mac-before") -> dict:
    """fresh=True: mutants/를 지우고 전체를 다시 돌린 직후 (make mutation-guards). 기존 결과와 달라도 새 기준으로 쓴다."""
    statuses = _statuses()
    if not statuses:
        raise SystemExit("mutmut 결과 없음 (먼저 uv run mutmut run)")
    out_file = RUNS[run][0]
    if out_file.exists() and not fresh:
        old = json.loads(out_file.read_text(encoding="utf-8"))
        same_code = all(_sha256(PROJECT_ROOT / s) == h for s, h in old["sources_sha256"].items())
        if same_code and old["statuses"] != statuses:
            # 독립 검토 지적: 전체 실행 뒤 일부 변형만 다시 돌린 상태를 collect하면 '테스트 추가 전' 표에 섞여 들어간다
            raise SystemExit("코드는 그대로인데 결과가 기존 전체 실행과 다름 = 부분 재실행이 섞임 → "
                             "followup으로 기록하거나, rm -rf mutants 후 전체를 다시 돌릴 것")
    unchecked = [n for n, s in statuses.items() if s == "not checked"]
    if unchecked:
        raise SystemExit(f"검사 안 된 변형 {len(unchecked)}개 → mutmut run을 끝까지 돌릴 것")
    survivors = {}
    for name in sorted(n for n, s in statuses.items() if s == "survived"):
        diff = [ln for ln in _mutmut("show", name).splitlines() if ln[:1] in "+-" and ln[:3] not in ("+++", "---")]
        minus = " ".join(ln[1:].strip() for ln in diff if ln.startswith("-"))
        plus = " ".join(ln[1:].strip() for ln in diff if ln.startswith("+"))
        survivors[name] = {"minus": minus, "plus": plus, "string_only": string_only(minus, plus)}
    # 추적 중인 파일의 변경만 본다 (서버의 측정 결과 폴더처럼 git에 없는 파일은 코드 상태와 무관)
    git = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True).stdout
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True).stdout
    result = {"tool": "mutmut 3.8.1", "commit": commit.strip(), "git_dirty": bool(git.strip()),
              "sources_sha256": {s: _sha256(PROJECT_ROOT / s) for s in SOURCES},
              "statuses": dict(sorted(statuses.items())), "survivors": survivors}
    result["run"] = run
    result["tests"] = TESTS_BY_RUN[run]
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return result


def followup(rerun: list[str], run: str = "mac-before") -> dict:
    """전체 실행 뒤 테스트를 추가하고 일부 변형만 다시 돌린 결과를 기록한다 (기준 표는 그대로 둔다).

    rerun은 다시 돌린 변형 이름 전부다. 지금 mutmut 결과에서 잡힘/생존을 읽어 나눈다 (다시 돌리지 않은 변형은
    결과가 기준과 같아 구분할 수 없으므로 이름을 직접 받는다). mutants/ 안의 테스트 사본이 저장소와 같아야 한다
    (다른 테스트로 돌린 결과를 기록하지 않도록)."""
    path = RUNS[run][0]
    base = json.loads(path.read_text(encoding="utf-8"))
    tests = TESTS_BY_RUN[run]
    for f in tests + COPIED_HELPERS:
        copy = PROJECT_ROOT / "mutants" / f
        if not copy.exists() or _sha256(copy) != _sha256(PROJECT_ROOT / f):
            raise SystemExit(f"mutants/{f}가 저장소 파일과 다름 → 복사한 뒤 해당 변형을 다시 돌릴 것")
    now = _statuses()
    bad = [n for n in rerun if n not in base["survivors"] or now.get(n) not in ("killed", "survived")]
    if bad:
        raise SystemExit(f"기준 생존 변형이 아니거나 지금 잡힘/생존이 아님: {bad}")
    surprise = sorted(n for n in base["survivors"] if n not in rerun and now.get(n) == "killed")
    if surprise:
        raise SystemExit(f"다시 돌린 목록에 없는데 잡힘으로 바뀜 (목록 누락?): {surprise}")
    base["followup"] = {"rerun_killed": sorted(n for n in rerun if now[n] == "killed"),
                        "rerun_survived": sorted(n for n in rerun if now[n] == "survived"),
                        "tests_sha256": {f: _sha256(PROJECT_ROOT / f) for f in tests + COPIED_HELPERS}}
    path.write_text(json.dumps(base, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return base["followup"]


def summarize(result: dict) -> dict[str, dict[str, int]]:
    """파일별 상태 개수 + 생존 중 문자열만 바뀐 것의 개수."""
    rows: dict[str, Counter] = {}
    for name, status in result["statuses"].items():
        rows.setdefault(module_of(name), Counter())[status] += 1
    for name, s in result["survivors"].items():
        if s["string_only"]:
            rows[module_of(name)]["survived_string_only"] += 1
    return {k: dict(v) for k, v in sorted(rows.items())}


def render_markdown(result: dict) -> str:
    rows = summarize(result)
    total = Counter()
    lines = ["| 파일 | 변형 수 | 잡힘 | 생존 (그중 문구만 바뀜) | 테스트 없음 | 기타 | 점수 |", "|---|---|---|---|---|---|---|"]

    def fmt(name: str, c: Counter | dict) -> str:
        n = sum(c.get(s, 0) for s in STATUSES)
        killed, surv, nt = c.get("killed", 0), c.get("survived", 0), c.get("no tests", 0)
        other = n - killed - surv - nt
        return (f"| {name} | {n} | {killed} | {surv} ({c.get('survived_string_only', 0)}) | {nt} | {other} | "
                f"{100 * killed / n:.1f}% |")

    for mod, c in rows.items():
        lines.append(fmt(f"`{mod}`", c))
        total.update(c)
    lines.append(fmt("**합계**", total))
    cats = Counter(category(s) for s in result["survivors"].values())
    lines += ["", "살아남은 변형의 기계적 분류 (규칙: `mutation_guards.category`)", "",
              "| 분류 | 개수 |", "|---|---|", *(f"| {c} | {cats.get(c, 0)} |" for c in CATEGORIES)]
    if fu := result.get("followup"):
        k, sv = len(fu["rerun_killed"]), len(fu["rerun_survived"])
        fname = RUNS[result.get("run", "mac-before")][0].name
        lines += ["", (f"전체 실행 뒤 테스트를 추가하고 생존 변형 {k + sv}개를 골라 다시 돌림: 잡힘 {k}, 여전히 생존 {sv} "
                       f"(목록: {fname} `followup`). 위 표는 추가 전 값이다.")]
    vfile = VERDICT_FILES.get(result.get("run", ""))
    if vfile is not None and vfile.exists():
        import yaml
        v = yaml.safe_load(vfile.read_text(encoding="utf-8"))
        if v["run"] == result.get("run"):
            codes = Counter(v["mutants"][n] for n in result["survivors"] if n in v["mutants"])
            by_verdict = Counter()
            for code, n in codes.items():
                by_verdict[v["reasons"][code]["verdict"]] += n
            names = {"equivalent": "동등", "gap": "남긴 공백", "untested": "일부러 검사 안 함 (문구)"}
            killed = set((result.get("followup") or {}).get("rerun_killed", []))
            later = Counter(v["mutants"][n] for n in killed)
            lines += ["", f"생존 변형마다의 판정 (eval/mutation/verdicts.yaml, {sum(codes.values())}개)", "",
                      "| 판정 | 개수 | 그중 테스트 추가 후 잡힘 | 이유 코드 (개수, 괄호는 추가 후 잡힘) |", "|---|---|---|---|"]
            for verdict in VERDICTS:
                detail = ", ".join(f"`{c}` {n}" + (f" ({later[c]})" if later[c] else "")
                                   for c, n in sorted(codes.items(), key=lambda x: (-x[1], x[0]))
                                   if v["reasons"][c]["verdict"] == verdict)
                k_v = sum(n for c, n in later.items() if v["reasons"][c]["verdict"] == verdict)
                lines.append(f"| {names[verdict]} | {by_verdict[verdict]} | {k_v} | {detail} |")
    return "\n".join(lines)


def _func_of(mutant: str) -> str:
    """secure_fin_agent.agent.graph.x_build_graph__mutmut_10 → agent/graph.py::x_build_graph (번호를 뺀 함수)."""
    return f"{module_of(mutant)}::{mutant.split('.')[-1].rsplit('__mutmut_', 1)[0]}"


def inherit(new_run: str = "linux-day18", old_run: str = "linux-after") -> dict:
    """새 실행의 생존 변형에 옛 판정을 물려준다. 같은 함수에서 같은 줄(minus)을 같은 줄(plus)로 바꾼 변형이면 같은 판정.
    물려받지 못한 변형은 규칙(VERDICT_RULES)이 붙은 이유면 그 이유로, 아니면 PENDING (사람이 판정). 결과: VERDICT_FILES[new_run]."""
    import yaml
    old_res = json.loads(RUNS[old_run][0].read_text(encoding="utf-8"))
    new_res = json.loads(RUNS[new_run][0].read_text(encoding="utf-8"))
    old_v = yaml.safe_load(VERDICT_FILES[old_run].read_text(encoding="utf-8"))
    by_key = {}
    for name, s in old_res["survivors"].items():
        if name in old_v["mutants"]:
            by_key.setdefault((_func_of(name), s["minus"], s["plus"]), set()).add(old_v["mutants"][name])
    rule_code = {r["rule"]: c for c, r in old_v["reasons"].items() if r.get("rule")}
    mutants, how = {}, Counter()
    for name, s in sorted(new_res["survivors"].items()):
        codes = by_key.get((_func_of(name), s["minus"], s["plus"]), set())
        rule = next((r for r, f in VERDICT_RULES.items() if f(s)), None)
        if len(codes) == 1:
            mutants[name], src = next(iter(codes)), "inherited"
        elif rule is not None:
            mutants[name], src = rule_code[rule], "rule"
        else:
            mutants[name], src = PENDING, "pending"
        how[src] += 1
    used = set(mutants.values()) - {PENDING}
    out = {"run": new_run, "inherited_from": old_run, "reasons": {c: r for c, r in old_v["reasons"].items() if c in used},
           "mutants": mutants}
    VERDICT_FILES[new_run].write_text("# 3차(Day 18) 생존 변형 판정. 같은 변형은 2차 판정을 물려받았다 (mutation_guards.inherit).\n"
                                      "# PENDING은 아직 판정하지 않은 새 변형이다.\n"
                                      + yaml.safe_dump(out, allow_unicode=True, sort_keys=False, width=200), encoding="utf-8")
    return dict(how)


def report() -> None:
    """결과 파일이 있는 실행마다 문서의 해당 표를 다시 만든다."""
    text = DOC.read_text(encoding="utf-8")
    for run, (path, begin, end) in RUNS.items():
        if not path.exists():
            continue
        table = render_markdown(json.loads(path.read_text(encoding="utf-8")))
        start, stop = text.index(begin) + len(begin), text.index(end)
        text = text[:start] + "\n" + table + "\n" + text[stop:]
        print(f"[{run}]\n{table}\n")
    DOC.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    if sys.argv[1] == "followup":   # followup [--run X] 이름목록파일
        run = sys.argv[sys.argv.index("--run") + 1] if "--run" in sys.argv else "mac-before"
        names = Path(sys.argv[-1]).read_text(encoding="utf-8").split()
        print(followup(names, run=run) | {"tests_sha256": "..."})
    else:
        run = sys.argv[sys.argv.index("--run") + 1] if "--run" in sys.argv else "mac-before"
        {"collect": lambda: collect(fresh="--fresh" in sys.argv, run=run), "report": report,
         "inherit": lambda: print(inherit())}[sys.argv[1]]()

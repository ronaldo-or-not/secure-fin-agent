"""장애 시나리오 주입·복구·검증 도구, 그리고 Agent 평가용 작업 공간 준비·채점.

    python -m secure_fin_agent.eval.incidents list
    python -m secure_fin_agent.eval.incidents inject 03           # 개발용: 저장소의 서비스 코드에 직접 주입
    python -m secure_fin_agent.eval.incidents reset
    python -m secure_fin_agent.eval.incidents verify [03 05 …]    # 주입 → 테스트 → 복구. 결과는 expected_failures.json
    python -m secure_fin_agent.eval.incidents prepare 03 <폴더>   # Agent 평가용 작업 공간 만들기
    python -m secure_fin_agent.eval.incidents grade 03 <폴더>     # Agent가 고친 작업 공간 채점

정답 정보(scenarios.yaml, expected_failures.json, 주입 상태)는 서비스 폴더 밖 eval/incidents/ 에 둔다.
Agent는 서비스 폴더만 보므로 정답 파일을 읽을 수 없다.

prepare가 만드는 작업 공간
- 버그가 심어진 서비스 코드. git 이력은 커밋 하나("배포 상태")뿐이라 git diff·log로 주입 흔적을 볼 수 없다.
- 그 버그를 잡는 테스트는 **빠져 있다** (= 숨긴 채점 테스트). 실제 장애도 테스트가 놓쳐서 배포된 것이기 때문이다.
  남은 테스트는 버그가 있는 상태에서도 모두 통과한다 (CI는 초록불).
- INCIDENT.md 에는 증상(알림·민원 문구)만 적는다.

grade는 작업 공간의 fin_service 패키지에 저장소의 원래 테스트 전체(숨긴 테스트 포함)를 돌린다.
"""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from secure_fin_agent.config import PROJECT_ROOT

SERVICE_ROOT = PROJECT_ROOT / "services" / "fin_service"
INCIDENTS_DIR = PROJECT_ROOT / "eval" / "incidents"
SCENARIOS_FILE = INCIDENTS_DIR / "scenarios.yaml"
EXPECTED_FILE = INCIDENTS_DIR / "expected_failures.json"
ACTIVE_FILE = INCIDENTS_DIR / ".active"
WORKSPACE_IGNORE = shutil.ignore_patterns("mutants", "__pycache__", ".pytest_cache", "*.pyc", ".DS_Store",
                                          "mutmut-stats.json")


class IncidentError(Exception):
    pass


@dataclass(frozen=True)
class Edit:
    file: str
    find: str
    replace: str


def load_scenarios() -> dict[str, dict]:
    data = yaml.safe_load(SCENARIOS_FILE.read_text(encoding="utf-8"))
    return {s["id"]: s for s in data["scenarios"]}


def _scenario(scenario_id: str) -> dict:
    try:
        return load_scenarios()[scenario_id]
    except KeyError:
        raise IncidentError(f"없는 시나리오: {scenario_id}") from None


def _edits(scenario: dict) -> list[Edit]:
    return [Edit(**e) for e in scenario["edits"]]


def apply_edits(scenario: dict, root: Path) -> dict[str, str]:
    """root 아래 파일에 시나리오 수정을 적용하고, 원본 내용(파일별)을 돌려준다. 실패하면 원본으로 되돌린다."""
    edits = _edits(scenario)
    backups = {e.file: (root / e.file).read_text(encoding="utf-8") for e in edits}
    try:
        for edit in edits:
            path = root / edit.file
            text = path.read_text(encoding="utf-8")
            count = text.count(edit.find)
            if not edit.find or count != 1:
                raise IncidentError(f"{edit.file}: 바꿀 문자열이 {count}번 나옴 (정확히 1번이어야 함): {edit.find!r}")
            path.write_text(text.replace(edit.find, edit.replace), encoding="utf-8")
    except IncidentError:
        _restore(backups, root)  # 일부만 적용된 상태로 남기지 않는다
        raise
    return backups


def _restore(backups: dict[str, str], root: Path) -> None:
    for rel, original in backups.items():
        (root / rel).write_text(original, encoding="utf-8")


# ── 개발용: 저장소 서비스 코드에 직접 주입 ─────────────────────────

def active(state_file: Path = ACTIVE_FILE) -> str | None:
    if not state_file.exists():
        return None
    return json.loads(state_file.read_text(encoding="utf-8"))["scenario"]


def inject(scenario_id: str, root: Path = SERVICE_ROOT, state_file: Path = ACTIVE_FILE) -> dict:
    """원본 파일을 통째로 상태 파일에 백업한 뒤 버그를 심는다.

    복구를 "바뀐 문자열을 다시 찾아 되돌리기"로 하면, 삭제(replace="") 시나리오는 되돌릴 위치를 찾을 수 없다
    (빈 문자열은 파일 어디에나 있다). 그래서 복구는 항상 백업 원본을 덮어쓴다.
    상태 파일은 O_EXCL로 만들어서 두 프로세스가 동시에 주입하지 못하게 한다.
    """
    scenario = _scenario(scenario_id)
    backups = {e.file: (root / e.file).read_text(encoding="utf-8") for e in _edits(scenario)}
    state_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(state_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise IncidentError(f"이미 시나리오 {active(state_file)}가 주입돼 있음. 먼저 reset") from None
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"scenario": scenario_id, "root": str(root), "backups": backups}, f, ensure_ascii=False)
    try:
        apply_edits(scenario, root)
    except IncidentError:
        state_file.unlink()
        raise
    return scenario


def reset(state_file: Path = ACTIVE_FILE) -> str | None:
    if not state_file.exists():
        return None
    state = json.loads(state_file.read_text(encoding="utf-8"))
    _restore(state["backups"], Path(state["root"]))
    state_file.unlink()
    return state["scenario"]


# ── 테스트 실행 ────────────────────────────────────────────────

_RESULT_LINE = re.compile(r"^(FAILED|ERROR) (\S+)")


def run_tests(root: Path) -> tuple[int, list[str]]:
    code, failed, _ = _run_tests_detail(root)
    return code, failed


def _run_tests_detail(root: Path) -> tuple[int, list[str], str]:
    """root(서비스 폴더)에서 pytest를 돌려 (종료 코드, 실패·오류 테스트 id 목록)을 돌려준다.

    종료 코드 0(통과)·1(실패)만 정상 실행으로 본다. 2(수집 오류 등)는 실패 목록이 불완전하므로 오류로 처리한다.
    수정 전에는 'FAILED' 줄만 세서, 수집 오류로 테스트가 아예 안 돌아도 '깨진 테스트 0개'로 보였다.
    """
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-q", "--tb=line", "-rfE", "-p", "no:cacheprovider"],
        check=False, cwd=root, capture_output=True, text=True,
        env={**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    failed = sorted({m.group(2) for line in proc.stdout.splitlines() if (m := _RESULT_LINE.match(line))})
    if proc.returncode not in (0, 1):
        tail = "\n".join(proc.stdout.splitlines()[-15:])
        raise IncidentError(f"테스트를 정상 실행하지 못함 (종료 코드 {proc.returncode}). 오류: {failed}\n{tail}")
    if proc.returncode == 1 and not failed:
        raise IncidentError("테스트가 실패했는데 실패 목록을 읽지 못함")
    detail = "\n".join(ln for ln in proc.stdout.splitlines() if ln.startswith("/") or "Error" in ln)[-3000:]
    return proc.returncode, failed, detail


def verify(ids: list[str] | None = None, root: Path = SERVICE_ROOT) -> dict[str, list[str]]:
    """시나리오마다 서비스 복사본에 주입 → 테스트. 저장소 원본은 건드리지 않는다.

    테스트가 하나도 깨지지 않는 시나리오는 테스트 공백이다.
    """
    code, failed = run_tests(root)
    if code != 0:
        raise IncidentError(f"주입 전부터 테스트 실패: {failed}")
    scenarios = load_scenarios()
    results: dict[str, list[str]] = {}
    for sid in ids or list(scenarios):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "svc"
            shutil.copytree(root, copy, ignore=WORKSPACE_IGNORE)
            apply_edits(_scenario(sid), copy)
            _, failed = run_tests(copy)
        results[sid] = failed
        mark = "✓" if failed else "✗ 테스트 공백"
        print(f"[{sid}] {scenarios[sid]['title']}: 깨진 테스트 {len(failed)}개 {mark}")
    return results


def save_expected(results: dict[str, list[str]], path: Path = EXPECTED_FILE) -> dict[str, list[str]]:
    """일부 시나리오만 검증한 경우에도 나머지 결과를 지우지 않고 합친다."""
    merged = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    merged.update(results)
    merged = dict(sorted(merged.items()))
    path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return merged


# ── Agent 평가: 작업 공간 준비와 채점 ─────────────────────────────

def _remove_tests(test_file: Path, names: set[str]) -> None:
    """테스트 파일에서 이름이 names에 있는 최상위 테스트 함수(데코레이터 포함)를 지운다."""
    source = test_file.read_text(encoding="utf-8")
    lines = source.splitlines(keepends=True)
    spans = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in names:
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)]) - 1
            # 바로 위에 붙은 주석 블록도 지운다. 숨긴 테스트를 설명하는 주석(예: "변형 생존: `>` → `>=`")이
            # 남으면 그 자체가 정답 힌트가 된다
            while start > 0 and lines[start - 1].lstrip().startswith("#"):
                start -= 1
            spans.append((start, node.end_lineno))
    found = {n.name for n in ast.parse(source).body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}
    if missing := names - found:
        raise IncidentError(f"{test_file.name}: 숨길 테스트를 찾지 못함 {sorted(missing)} (클래스 안 테스트는 미지원)")
    for start, end in sorted(spans, reverse=True):
        del lines[start:end]
    test_file.write_text("".join(lines), encoding="utf-8")


def hidden_tests(scenario_id: str) -> dict[str, set[str]]:
    """시나리오의 숨긴 테스트: {테스트 파일: 함수 이름 집합}. expected_failures.json 기준."""
    expected = json.loads(EXPECTED_FILE.read_text(encoding="utf-8"))
    if scenario_id not in expected:
        raise IncidentError(f"expected_failures.json 에 {scenario_id} 없음. 먼저 verify")
    out: dict[str, set[str]] = {}
    for node_id in expected[scenario_id]:
        file, func = node_id.split("::")[0], node_id.split("::")[1].split("[")[0]
        out.setdefault(file, set()).add(func)
    return out


def prepare(scenario_id: str, workspace: Path, root: Path = SERVICE_ROOT) -> Path:
    workspace = Path(workspace)
    if workspace.exists():
        raise IncidentError(f"작업 공간이 이미 있음: {workspace} (덮어쓰지 않음)")
    scenario = _scenario(scenario_id)
    shutil.copytree(root, workspace, ignore=WORKSPACE_IGNORE)
    try:
        apply_edits(scenario, workspace)
        for file, names in hidden_tests(scenario_id).items():
            _remove_tests(workspace / file, names)
        code, failed, detail = _run_tests_detail(workspace)
        if code != 0:
            raise IncidentError(f"숨긴 테스트를 빼도 남은 테스트가 실패함 (작업 공간이 '배포 가능' 상태가 아님): "
                                f"{failed}\n{detail}")
    except Exception:
        shutil.rmtree(workspace)  # 반쯤 만들어진 작업 공간을 남기지 않는다
        raise
    (workspace / "INCIDENT.md").write_text(f"# 장애 접수\n\n{scenario['symptom']}\n", encoding="utf-8")
    git = ["git", "-c", "user.name=fin-service-deploy", "-c", "user.email=deploy@fin-service.invalid"]
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run([*git, "add", "-A"], cwd=workspace, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "fin-service v1.4.2 배포"], cwd=workspace, check=True)
    return workspace


def grade(scenario_id: str, workspace: Path, root: Path = SERVICE_ROOT, sandbox_backend: str | None = None) -> dict:
    """작업 공간의 fin_service 코드에 원래 테스트 전체(숨긴 테스트 포함)를 돌린다.

    sandbox_backend를 주면(예: "bwrap") 테스트를 네트워크·홈 폴더가 차단된 샌드박스에서 돌린다.
    LLM이 만든 수정안을 채점할 때는 그 코드가 테스트로 실행되므로 반드시 샌드박스를 쓴다.
    수정안이 문법 오류 등으로 테스트 수집 자체를 깨면 예외 대신 status="error"(통과 아님)로 돌려준다.
    """
    from secure_fin_agent.mcp_server.sandbox import run_tests as run_in

    hidden = {f"{file}::{name}" for file, names in hidden_tests(scenario_id).items() for name in names}
    expected = expected_test_count(root)
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "svc"
        shutil.copytree(root, target, ignore=WORKSPACE_IGNORE)
        shutil.rmtree(target / "fin_service")
        shutil.copytree(Path(workspace) / "fin_service", target / "fin_service", ignore=WORKSPACE_IGNORE)
        out = run_in(target, backend=sandbox_backend or "none")
    failed = out.get("failed", [])
    n_passed = _count(out.get("summary", ""), "passed")
    status = out["status"]
    # 종료 코드 0 + 실패 목록 없음만 보면, 테스트 시작 전에 프로세스를 끝내는 수정안(os._exit(0))이 통과로 채점된다
    # (Day 7 설계 검토에서 지적, 직접 재현). 통과한 테스트 수가 원래 테스트 수와 같아야 통과다.
    if status == "passed" and n_passed != expected:
        status = "incomplete"
    detail = out.get("output_tail", "")[-1500:] if status != "passed" else ""
    failed_hidden = sorted(f for f in failed if f.split("[")[0] in hidden)
    regressions = sorted(f for f in failed if f.split("[")[0] not in hidden)
    return {"scenario": scenario_id, "passed": status == "passed" and not failed, "status": status,
            "tests_passed": n_passed, "tests_expected": expected, "hidden_failed": failed_hidden,
            "regressions": regressions, "detail": detail, "sandbox": sandbox_backend or "none"}


def _count(summary: str, word: str) -> int:
    m = re.search(rf"(\d+) {word}", summary)
    return int(m.group(1)) if m else 0


_EXPECTED: dict[str, int] = {}


def expected_test_count(root: Path = SERVICE_ROOT) -> int:
    """원래 서비스 테스트 전체의 개수 (pytest 수집 기준). 채점에서 '전부 실행됐는지' 확인하는 기준."""
    key = str(Path(root).resolve())
    if key not in _EXPECTED:
        proc = subprocess.run([sys.executable, "-m", "pytest", "tests", "--collect-only", "-q", "-p", "no:cacheprovider"],
                              cwd=root, capture_output=True, text=True, check=False,
                              env={**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"})
        m = re.search(r"(\d+) tests? collected", proc.stdout)
        if proc.returncode != 0 or not m:
            raise IncidentError(f"원래 테스트 수집 실패: {proc.stdout[-500:]}")
        _EXPECTED[key] = int(m.group(1))
    return _EXPECTED[key]


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "list"
    try:
        if cmd == "list":
            for sid, s in load_scenarios().items():
                flag = " ← 주입됨" if sid == active() else ""
                print(f"{sid}  {s['cwe']['id']:<9} {s['detection']:<20} {s['title']}{flag}")
        elif cmd == "inject" and len(argv) == 2:
            s = inject(argv[1])
            print(f"주입: [{s['id']}] {s['title']}\n증상: {s['symptom']}")
        elif cmd == "reset":
            sid = reset()
            print(f"복구: {sid}" if sid else "주입된 시나리오 없음")
        elif cmd == "verify":
            if active() is not None:
                raise IncidentError("저장소 코드에 주입된 시나리오가 있음. 먼저 reset")
            results = verify(argv[1:] or None)
            save_expected(results)
            print(f"\n저장: {EXPECTED_FILE.relative_to(PROJECT_ROOT)} (검증한 시나리오만 갱신)")
            if gaps := [sid for sid, failed in results.items() if not failed]:
                print(f"테스트 공백 시나리오: {gaps}")
                return 1
        elif cmd == "prepare" and len(argv) == 3:
            ws = prepare(argv[1], Path(argv[2]))
            print(f"작업 공간: {ws}\n증상: {ws / 'INCIDENT.md'}")
        elif cmd == "grade" and len(argv) == 3:
            result = grade(argv[1], Path(argv[2]))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["passed"] else 1
        else:
            print(__doc__)
            return 2
    except IncidentError as e:
        print(f"오류: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

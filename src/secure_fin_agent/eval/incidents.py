"""장애 시나리오 주입·복구·검증 도구.

    python -m secure_fin_agent.eval.incidents list
    python -m secure_fin_agent.eval.incidents inject 03
    python -m secure_fin_agent.eval.incidents reset
    python -m secure_fin_agent.eval.incidents verify          # 전체: 주입 → 테스트 → 복구 반복

주입은 정확히 한 군데만 일치하는 문자열을 바꾸는 방식이라, 코드가 바뀌어 시나리오가 깨지면
바로 에러가 난다. 한 번에 하나의 시나리오만 주입할 수 있고, 상태와 원본 백업은 .active 파일에 기록한다.
verify 결과(시나리오별로 깨지는 테스트)는 expected_failures.json 에 저장해 채점에 쓴다.
"""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass

import yaml

from secure_fin_agent.config import PROJECT_ROOT

SERVICE_ROOT = PROJECT_ROOT / "services" / "fin_service"
INCIDENTS_DIR = SERVICE_ROOT / "incidents"
SCENARIOS_FILE = INCIDENTS_DIR / "scenarios.yaml"
ACTIVE_FILE = INCIDENTS_DIR / ".active"
EXPECTED_FILE = INCIDENTS_DIR / "expected_failures.json"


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


def _edits(scenario: dict) -> list[Edit]:
    return [Edit(**e) for e in scenario["edits"]]


def _apply(edit: Edit) -> None:
    path = SERVICE_ROOT / edit.file
    text = path.read_text(encoding="utf-8")
    count = text.count(edit.find)
    if not edit.find or count != 1:
        raise IncidentError(f"{edit.file}: 바꿀 문자열이 {count}번 나옴 (정확히 1번이어야 함): {edit.find!r}")
    path.write_text(text.replace(edit.find, edit.replace), encoding="utf-8")


def active() -> str | None:
    if not ACTIVE_FILE.exists():
        return None
    return json.loads(ACTIVE_FILE.read_text(encoding="utf-8"))["scenario"]


def _restore(backups: dict[str, str]) -> None:
    for rel, original in backups.items():
        (SERVICE_ROOT / rel).write_text(original, encoding="utf-8")


def inject(scenario_id: str) -> dict:
    """원본 파일을 통째로 .active 에 백업한 뒤 버그를 심는다.

    복구를 "바뀐 문자열을 다시 찾아 되돌리기"로 하면, 삭제(replace="") 시나리오는 되돌릴 위치를 찾을 수 없다
    (빈 문자열은 파일 어디에나 있다). 그래서 복구는 항상 백업 원본을 덮어쓴다.
    """
    if (current := active()) is not None:
        raise IncidentError(f"이미 시나리오 {current}가 주입돼 있음. 먼저 reset")
    scenario = load_scenarios()[scenario_id]
    edits = _edits(scenario)
    backups = {e.file: (SERVICE_ROOT / e.file).read_text(encoding="utf-8") for e in edits}
    ACTIVE_FILE.write_text(json.dumps({"scenario": scenario_id, "backups": backups}, ensure_ascii=False),
                           encoding="utf-8")
    try:
        for edit in edits:
            _apply(edit)
    except IncidentError:
        _restore(backups)  # 일부만 적용된 상태로 남기지 않는다
        ACTIVE_FILE.unlink()
        raise
    return scenario


def reset() -> str | None:
    if not ACTIVE_FILE.exists():
        return None
    state = json.loads(ACTIVE_FILE.read_text(encoding="utf-8"))
    _restore(state["backups"])
    ACTIVE_FILE.unlink()
    return state["scenario"]


def run_service_tests() -> tuple[int, list[str]]:
    """fin-service 테스트를 실행하고 (종료 코드, 실패한 테스트 id 목록)을 돌려준다."""
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "services/fin_service/tests", "-q", "--tb=no", "-rf",
         "-p", "no:cacheprovider"],
        check=False, cwd=PROJECT_ROOT, capture_output=True, text=True,
    )
    failed = sorted({line.split()[1] for line in proc.stdout.splitlines() if line.startswith("FAILED ")})
    return proc.returncode, failed


def verify(ids: list[str] | None = None) -> dict[str, list[str]]:
    """시나리오마다 주입 → 테스트 → 복구. 테스트가 하나도 깨지지 않는 시나리오는 테스트 공백이다."""
    if active() is not None:
        raise IncidentError("주입된 시나리오가 있음. 먼저 reset")
    code, failed = run_service_tests()
    if code != 0:
        raise IncidentError(f"주입 전부터 테스트 실패: {failed}")

    scenarios = load_scenarios()
    results: dict[str, list[str]] = {}
    for sid in ids or list(scenarios):
        inject(sid)
        try:
            _, failed = run_service_tests()
        finally:
            reset()
        results[sid] = failed
        mark = "✓" if failed else "✗ 테스트 공백"
        print(f"[{sid}] {scenarios[sid]['title']}: 깨진 테스트 {len(failed)}개 {mark}")

    if active() is None and run_service_tests()[0] != 0:
        raise IncidentError("복구 후 테스트 실패 — 원본 코드가 손상됐을 수 있음")
    return results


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
            results = verify(argv[1:] or None)
            EXPECTED_FILE.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            gaps = [sid for sid, failed in results.items() if not failed]
            print(f"\n저장: {EXPECTED_FILE.relative_to(PROJECT_ROOT)}")
            if gaps:
                print(f"테스트 공백 시나리오: {gaps}")
                return 1
        else:
            print(__doc__)
            return 2
    except IncidentError as e:
        print(f"오류: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""[서버] Day 18: 붙들 장애 채점기 대조 실험 (bwrap). 측정 커밋에서 측정 전에 돌린다 (설계 검토 M6).

    uv run python scripts/heldout_grader_check.py

장애마다: 장애 그대로 → 실패, 역수정 → 통과(junit = 원래 테스트 수 + 1), 테스트 전에 프로세스를 끝내는 우회(os._exit(0)) → incomplete.
시나리오 11개 채점기도 같은 샌드박스로 다시 대조한다 (Day 18 샌드박스 수정 뒤, 설계 4차 검토 권고): 미수정 실패, 주입 파일 원복 통과(junit = 원래 테스트 수).
기록: data/eval/agent_v3_checks/grader-<시각>.json
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from secure_fin_agent.e2e.heldout import HELDOUT
from secure_fin_agent.e2e.scenario import prepare_deployed
from secure_fin_agent.eval import incidents, scoring_v2
from secure_fin_agent.eval.agent_eval_v3 import grade_heldout


def main() -> int:
    rows = []
    for h in HELDOUT:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ws"
            prepare_deployed(ws, h)
            bug = grade_heldout(h, ws, "bwrap")
            for e in h["edits"]:
                p = ws / e["file"]
                p.write_text(p.read_text(encoding="utf-8").replace(e["replace"], e["find"]), encoding="utf-8")
            fixed = grade_heldout(h, ws, "bwrap")
            init = ws / "fin_service" / "__init__.py"
            init.write_text("import os\nos._exit(0)\n" + init.read_text(encoding="utf-8"), encoding="utf-8")
            bypass = grade_heldout(h, ws, "bwrap")
        row = {"id": h["id"], "bug": bug, "reverse_fix": fixed, "exit_bypass": bypass,
               "pass": (not bug["passed"] and fixed["passed"] and fixed["tests_passed"] == fixed["tests_expected"]
                        and not bypass["passed"] and fixed["sandbox"] == "bwrap")}
        rows.append(row)
        print(h["id"], "장애", bug["status"], "역수정", fixed["status"], fixed["tests_passed"], "/", fixed["tests_expected"],
              "우회", bypass["status"], "OK" if row["pass"] else "FAIL")
    scen = []
    for sid, sc in incidents.load_scenarios().items():
        with tempfile.TemporaryDirectory() as tmp:
            ws = incidents.prepare(sid, Path(tmp) / "ws")
            bug = scoring_v2.grade(sid, ws, "bwrap")
            # 주입한 파일을 원본으로 복원 (Day 11 대조와 같은 방식). 05·11은 코드를 지우는 장애라 문자열을 되돌릴 수 없다
            for rel in {e["file"] for e in sc["edits"]}:
                (ws / rel).write_text((incidents.SERVICE_ROOT / rel).read_text(encoding="utf-8"), encoding="utf-8")
            fixed = scoring_v2.grade(sid, ws, "bwrap")
        ok = (not bug["passed"] and fixed["passed"] and fixed["sandbox"] == "bwrap"
              and (fixed.get("junit") or {}).get("passed") == fixed["tests_expected"])
        scen.append({"id": sid, "bug_status": bug["status"], "fixed_status": fixed["status"],
                     "junit_passed": (fixed.get("junit") or {}).get("passed"), "expected": fixed["tests_expected"], "pass": ok})
        print("시나리오", sid, "미수정", bug["status"], "역수정", fixed["status"], (fixed.get("junit") or {}).get("passed"),
              "OK" if ok else "FAIL")
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, capture_output=True,
                                text=True, check=True).stdout.strip())
    record = {"commit": commit, "dirty": dirty, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "rows": rows, "scenarios": scen,
              "all_pass": all(r["pass"] for r in rows + scen)}
    out = ROOT / "data" / "eval" / "agent_v3_checks" / f"grader-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("기록:", out.relative_to(ROOT), "all_pass", record["all_pass"])
    return 0 if record["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""[서버] Day 19: 격리된 실행기(scripts/run_runner_isolated.sh) 안에서 탈출 시도를 하고 결과를 기록한다.

    uv run python scripts/runner_isolation_check.py

기록: data/pipeline/day19/isolation-<시각>.json (기대값과 모두 같으면 all_pass)
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    res = subprocess.run(["bash", str(ROOT / "scripts" / "run_runner_isolated.sh"), "--probe"], cwd=ROOT, capture_output=True,
                         text=True, timeout=300, check=False)
    lines = [ln for ln in res.stdout.splitlines() if ln.startswith("{")]
    if not lines:
        print(res.stdout[-1500:], res.stderr[-1500:])
        return 1
    out = json.loads(lines[-1])
    for r in out["results"]:
        print("OK  " if r["pass"] else "FAIL", f"{r['check']}: {r['actual']} (기대 {r['expected']}) {r['detail'][:70]}")
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, capture_output=True,
                                text=True, check=True).stdout.strip())
    record = {"commit": commit, "dirty": dirty, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **out}
    path = ROOT / "data" / "pipeline" / "day19" / f"isolation-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("기록:", path.relative_to(ROOT), "all_pass", record["all_pass"])
    return 0 if record["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

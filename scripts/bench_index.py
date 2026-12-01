"""[서버] Day 20: 장애마다 검색 색인을 만들 때 임베딩 모델을 매번 올리는 것(전)과 한 번만 올리는 것(후)의 시간.

    uv run python scripts/bench_index.py [--n 3]

실행기와 같은 함수(agent.run.build_search)를 장애 작업 공간 n개에 차례로 부른다. 조건마다 새 프로세스에서 돌려
앞 조건이 올린 모델이 메모리에 남지 않게 한다. 기록: data/eval/opt/index-<시각>.json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHILD = """
import json, sys, tempfile, time
from pathlib import Path
from secure_fin_agent.agent.run import build_search
from secure_fin_agent.eval import incidents
reuse, n = sys.argv[1] == "1", int(sys.argv[2])
rows = []
with tempfile.TemporaryDirectory() as tmp:
    for i, sid in enumerate(sorted(incidents.load_scenarios())[:n]):
        ws = incidents.prepare(sid, Path(tmp) / sid)
        t = time.perf_counter()
        _, stats = build_search(ws, "vector", reuse_encoder=reuse)
        rows.append({"incident": i + 1, "total_s": round(time.perf_counter() - t, 2), **stats})
print(json.dumps(rows))
"""


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--n", type=int, default=3)
    args = p.parse_args()
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, capture_output=True, check=True,
                                text=True).stdout.strip())
    out = {"commit": commit, "dirty": dirty, "n": args.n, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "conditions": {}}
    for name, flag in (("before_reload_each", "0"), ("after_reuse", "1")):
        with tempfile.TemporaryDirectory():
            res = subprocess.run([sys.executable, "-c", CHILD, flag, str(args.n)], cwd=ROOT, capture_output=True,
                                 text=True, check=True)
        rows = json.loads(res.stdout.strip().splitlines()[-1])
        out["conditions"][name] = rows
        print(name, [r["total_s"] for r in rows], "모델 로드", [r["encoder_seconds"] for r in rows])
    path = ROOT / "data" / "eval" / "opt" / f"index-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("기록:", path.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

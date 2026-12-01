"""[서버] 외부 모드로 PILOT·개발용 버그를 돌린다 (참고값, 결과는 data/eval/agent_external/exploratory/).

LLM 호출은 Mac의 관문(egress.serve)으로 가고, 테스트 실행은 서버의 bwrap 샌드박스에서 한다.
평가 시나리오 11개는 받지 않는다 (새 측정은 관문·설계 검토를 거친다).

    python -m secure_fin_agent.egress.run_external --socket ~/.sfa-egress/gw.sock pilot
    python -m secure_fin_agent.egress.run_external --socket ~/.sfa-egress/gw.sock dev --id dev1
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from secure_fin_agent.agent.graph import run_agent
from secure_fin_agent.agent.pilot import grade_pilot, prepare_pilot
from secure_fin_agent.agent.run import build_search
from secure_fin_agent.config import PROJECT_ROOT
from secure_fin_agent.egress.remote import remote_llm
from secure_fin_agent.eval.baseline import PILOT

OUT_DIR = PROJECT_ROOT / "data" / "eval" / "agent_external" / "exploratory"


def _recording(llm, log: list):
    def call(node, messages, schema):
        reply = llm(node, messages, schema)
        log.append({"node": node, "error": reply.error, "done_reason": reply.done_reason,
                    "prompt_tokens": reply.prompt_tokens, "output_tokens": reply.output_tokens,
                    "latency_s": reply.latency_s, "served_model": getattr(reply, "served_model", None)})
        return reply
    return call


def main(argv: list[str] | None = None) -> int:
    from secure_fin_agent.agent.devbugs import BY_ID, grade_dev, prepare_dev
    from secure_fin_agent.agent.policy import GuardedTools

    p = argparse.ArgumentParser()
    p.add_argument("--socket", required=True)
    p.add_argument("--requested-model", default="claude-opus-5-5", help="기록용: Mac 관문에 설정한 모델")
    p.add_argument("case", choices=["pilot", "dev"])
    p.add_argument("--id")
    p.add_argument("--max-attempts", type=int, default=3)
    args = p.parse_args(argv)
    if args.case == "dev" and args.id not in BY_ID:
        p.error(f"--id는 {sorted(BY_ID)} 중 하나")

    sock = Path(args.socket).expanduser()
    st = sock.parent.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:   # 공용 서버: 다른 계정이 소켓에 닿지 못하게
        p.error(f"소켓 디렉터리는 내 소유·권한 0700이어야 함: {sock.parent}")
    log: list = []
    llm = _recording(remote_llm(str(sock)), log)
    with tempfile.TemporaryDirectory() as tmp:
        ws = prepare_pilot(Path(tmp) / "ws") if args.case == "pilot" else prepare_dev(args.id, Path(tmp) / "ws")
        symptom = PILOT["symptom"] if args.case == "pilot" else BY_ID[args.id]["symptom"]
        index, index_stats = build_search(ws, "vector")
        tools = GuardedTools(ws, search=index, sandbox_backend="bwrap")
        t = time.perf_counter()
        result = run_agent(symptom, llm, tools, max_attempts=args.max_attempts)
        seconds = round(time.perf_counter() - t, 2)
        result["policy_denied"] = [d.as_dict() for d in tools.decisions if not d.allowed]
        if not result["diff"]:
            graded = None
        elif args.case == "pilot":
            graded = grade_pilot(ws, sandbox_backend="bwrap")
        else:
            graded = grade_dev(args.id, ws, sandbox_backend="bwrap")
    commit = subprocess.run(["git", "rev-parse", "HEAD"], check=False, cwd=PROJECT_ROOT, capture_output=True,
                            text=True).stdout.strip()
    case = args.case if args.case == "pilot" else args.id
    served = sorted({e["served_model"] for e in log if e["served_model"]})
    record = {"case": case, "mode": "external", "requested_model": args.requested_model, "served_models": served,
              "mixed_models": served not in ([], [args.requested_model]), "commit": commit or None,
              "index": index_stats, "seconds": seconds, "llm_log": log, **result, "hidden_grade": graded}
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / f"{case}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: record.get(k) for k in ("status", "stop_reason", "root_cause", "repro_valid", "attempts",
                                                  "seconds", "served_models", "hidden_grade")}, ensure_ascii=False))
    print("기록:", out.relative_to(PROJECT_ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

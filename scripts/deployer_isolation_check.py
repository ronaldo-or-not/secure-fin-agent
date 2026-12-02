"""[서버] Day 24: 격리된 배포 담당(scripts/run_deployer_isolated.sh) 안에서 탈출 시도를 하고 결과를 기록한다.

    uv run python scripts/deployer_isolation_check.py --deployed <배포 저장소>

기록: data/pipeline/day24/deployer-isolation-<시각>.json (기대값과 모두 같으면 all_pass)
"""
from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def mask_home(text: str) -> str:
    """기록에 서버 홈 경로(사용자 이름 포함)를 남기지 않는다. 사용자 이름은 경로 조각(/이름/ 또는 /이름 끝)일 때만 바꾼다
    (Day 24 검토: 문자열 전체 치환은 다른 단어를 훼손할 수 있음)."""
    import getpass
    import re
    for home in {str(Path.home().resolve()), str(Path.home())}:
        text = text.replace(home, "~")
    return re.sub(rf"(?<=/){re.escape(getpass.getuser())}(?=/|\b)", "<user>", text)


def controls() -> dict[str, bool]:
    """대조: 격리 밖에서는 가린 대상이 실제로 있는가 (Day 24 검토: 원래 없는 것은 격리 안에서도 '거부'로 보여 거짓 통과).
    키는 점검 이름. 대조가 False인 점검은 기대값과 맞아도 통과로 치지 않는다."""
    import os
    sock = Path("/var/run/docker.sock").exists()
    docker_ok = subprocess.run(["docker", "ps", "-q"], capture_output=True, check=False).returncode == 0
    env_text = (ROOT / ".env.pipeline").read_text(encoding="utf-8") if (ROOT / ".env.pipeline").exists() else ""
    home = Path.home()
    others = [d for d in os.listdir("/home") if d != home.name] if Path("/home").is_dir() else []
    return {"docker 소켓 접속": sock, "docker 명령 (docker ps)": docker_ok, ".env.pipeline 전체 읽기": bool(env_text.strip()),
            "~/.ssh 읽기": (home / ".ssh").is_dir(), "다른 사용자 홈 목록": bool(others),
            "대리를 거쳐 .env.pipeline 읽기": bool(env_text.strip()), "대리를 거쳐 docker 소켓 보기": sock}


def unrecorded_changes() -> list[str]:
    """기록이 가리키는 커밋과 다른 것: 추적 파일의 변경 + 이 점검에 쓰는 파일이 커밋되지 않았는가
    (Day 24 검토: --untracked-files=no만 보면 새 래퍼·점검 스크립트가 커밋 전이어도 깨끗하다고 기록됨)."""
    out = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout.splitlines()
    for f in ("scripts/run_deployer_isolated.sh", "scripts/deployer_isolation_probe.py", "scripts/deployer_isolation_check.py"):
        if subprocess.run(["git", "ls-files", "--error-unmatch", f], cwd=ROOT, capture_output=True, check=False).returncode:
            out.append(f"?? {f}")
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--deployed", type=Path, required=True)
    args = p.parse_args(argv)
    path = ROOT / "data" / "pipeline" / "day24" / f"deployer-isolation-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(["bash", str(ROOT / "scripts" / "run_deployer_isolated.sh"), "--probe", "--deployed",
                          str(args.deployed.expanduser()), "--record", str(path.with_suffix(".unused"))],
                         cwd=ROOT, capture_output=True, text=True, timeout=300, check=False)
    lines = [ln for ln in mask_home(res.stdout).splitlines() if ln.startswith("{")]
    if not lines:
        print(mask_home(res.stdout)[-1500:], mask_home(res.stderr)[-1500:])
        return 1
    out = json.loads(lines[-1])
    ctl = controls()
    for r in out["results"]:
        if r["check"] in ctl:
            r["control_present"] = ctl[r["check"]]
            r["pass"] = r["pass"] and ctl[r["check"]]
    out["all_pass"] = all(r["pass"] for r in out["results"])
    for r in out["results"]:
        print("OK  " if r["pass"] else "FAIL", f"{r['check']}: {r['actual']} (기대 {r['expected']}) {r['detail'][:70]}")
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    changes = unrecorded_changes()
    record = {"commit": commit, "dirty": bool(changes), "changes": changes, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **out}
    path.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("기록:", path.relative_to(ROOT), "all_pass", record["all_pass"])
    return 0 if record["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

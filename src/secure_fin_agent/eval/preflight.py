"""측정 전 관문. 측정 스크립트(retrieval_bench, compare_triage, 이후 기준선 측정)는 결과를 남기기 전에 이 검사를 통과해야 한다.

1. 커밋 확인: 결과 폴더를 뺀 작업 트리에 미커밋 변경이 있으면 거부한다.
   (Day 5: 정답 파일을 커밋하기 전에 측정해서, "정답을 결과보다 먼저 정했다"를 git으로 증명하지 못했다)
2. 설계 검토 기록: 정답 파일·측정 코드의 **현재 SHA-256**을 대상으로 한 검토 기록(eval/reviews/*.yaml)이 있어야 한다.
   기록에는 아래 측정 전 점검표에 대한 답이 모두 있어야 한다.
   (Day 5: 결과를 다 낸 뒤 검토를 받아서, 정답 정의 오류·불공정 비교·정렬 편향을 고치려면 재측정해야 했다)

탐색용 실행(--exploratory)은 두 검사를 건너뛰는 대신 결과를 exploratory/ 폴더에 쓰고, 문서 표에는 절대 들어가지 않는다.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import yaml

from secure_fin_agent.config import PROJECT_ROOT

REVIEWS_DIR = PROJECT_ROOT / "eval" / "reviews"

# 측정 전 점검표 (Day 5에 실제로 놓친 것들에서 나옴). 검토 기록은 각 항목에 비어 있지 않은 답을 가져야 한다
CHECKLIST = {
    "equal_budget": "비교하는 방법들의 예산(후보 수·시간·비용)이 같은가",
    "label_unit_alignment": "정답 라벨이 평가 단위(청크·함수 등)와 맞는지 기계적으로 확인했는가 (재사용 라벨이면 특히)",
    "edge_inputs": "빈 입력, 하나도 안 맞는 입력, 동점에서 각 방법이 어떻게 동작하는가",
    "independent_verification": "결과 검증이 독립적인가 (같은 코드의 출력으로 같은 코드를 확인하는 순환 검증이 아닌가)",
    "library_assumptions": "라이브러리 동작에 대한 가정을 문서나 실패 사례로 확인했는가",
    "pre_mortem": "결과가 틀렸다면 가장 그럴듯한 이유 3가지와 각각의 확인 방법",
}


class PreflightError(Exception):
    pass


def sha256(path: Path) -> str:
    """파일이면 내용의 해시, 폴더면 git이 추적하는 파일 전체(경로 + 내용)의 해시.

    폴더를 대상으로 쓰는 이유: 채점에 쓰는 서비스 코드·테스트 전체가 검토 후에 바뀌면 다시 검토해야 하기 때문이다
    (Day 7 설계 검토: 처음 대상 목록은 숨긴 테스트·서비스 테스트·채점기를 빠뜨려서, 결과를 본 뒤 바꿔도 관문이 못 막았음).
    """
    path = Path(path)
    if path.is_file():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    files = subprocess.run(["git", "ls-files", "-z", "--", str(path)], cwd=PROJECT_ROOT, capture_output=True,
                           check=True).stdout.decode().split("\0")
    h = hashlib.sha256()
    for rel in sorted(f for f in files if f):
        h.update(rel.encode() + b"\0" + hashlib.sha256((PROJECT_ROOT / rel).read_bytes()).digest())
    return h.hexdigest()


def _rel(path: Path) -> str:
    return Path(path).resolve().relative_to(PROJECT_ROOT).as_posix()


def require_committed(exclude: list[str]) -> None:
    pathspec = [".", *(f":(exclude){e}" for e in exclude)]
    out = subprocess.run(["git", "status", "--porcelain", "--", *pathspec], cwd=PROJECT_ROOT, capture_output=True,
                         text=True, check=True).stdout.strip()
    if out:
        raise PreflightError("미커밋 변경이 있어 측정하지 않음 (코드·정답을 먼저 커밋):\n" + out[:1000])


def find_review(targets: list[Path], reviews_dir: Path = REVIEWS_DIR) -> Path:
    """targets의 현재 해시를 모두 덮는 승인된 검토 기록을 찾는다. 없으면 PreflightError."""
    want = {_rel(t): sha256(t) for t in targets}
    problems = []
    for path in sorted(reviews_dir.glob("*.yaml")):
        rec = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        recorded = rec.get("targets") or {}
        if any(recorded.get(k) != v for k, v in want.items()):
            continue
        missing = [k for k in CHECKLIST if not str((rec.get("checklist") or {}).get(k, "")).strip()]
        if rec.get("verdict") != "approved":
            problems.append(f"{path.name}: verdict가 approved가 아님")
        elif missing:
            problems.append(f"{path.name}: 점검표 항목 답 없음 {missing}")
        else:
            return path
    detail = "\n".join(f"  {k}: {v}" for k, v in want.items())
    raise PreflightError("현재 정답·측정 코드에 대한 설계 검토 기록이 없음 (eval/reviews/*.yaml).\n"
                         f"대상 해시:\n{detail}\n" + ("\n".join(problems) if problems else "") +
                         "\n점검표 항목: " + ", ".join(CHECKLIST))


def check(targets: list[Path], exclude: list[str], exploratory: bool) -> dict:
    """측정 전 관문. 통과하면 결과에 남길 기록을 돌려준다."""
    if exploratory:
        return {"exploratory": True}
    require_committed(exclude)
    review = find_review(targets)
    return {"exploratory": False, "design_review": review.name}

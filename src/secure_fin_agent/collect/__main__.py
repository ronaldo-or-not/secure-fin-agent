"""[수집망] 수집 실행. API 키는 .env 에서 읽는다 (내부망에는 반입하지 않음).

    python -m secure_fin_agent.collect law     # 법령·행정규칙 → data/raw/law/<날짜>/
    python -m secure_fin_agent.collect fred    # 환율 → data/raw/fred/<날짜>/
    python -m secure_fin_agent.collect all
"""
from __future__ import annotations

import sys
from datetime import date

from dotenv import dotenv_values

from secure_fin_agent.collect import fred, law
from secure_fin_agent.config import PROJECT_ROOT, load_settings


def main(argv: list[str]) -> int:
    what = argv[0] if argv else "all"
    if what not in {"law", "fred", "all"}:
        print(__doc__)
        return 2
    env = dotenv_values(PROJECT_ROOT / ".env")
    cfg = load_settings()["collect"]
    raw = PROJECT_ROOT / load_settings()["paths"]["raw"]
    today = date.today().strftime("%Y%m%d")
    try:
        if what in {"law", "all"}:
            out = raw / "law" / today
            for target, names in (("law", cfg["laws"]), ("admrul", cfg["admin_rules"])):
                for path in law.collect(names, target, env.get("LAW_OC", ""), out):
                    print(f"법령 저장: {path.relative_to(PROJECT_ROOT)}")
        if what in {"fred", "all"}:
            for path in fred.collect_series(cfg["fred_series"], env.get("FRED_API_KEY", ""), raw / "fred" / today):
                print(f"FRED 저장: {path.relative_to(PROJECT_ROOT)}")
    except law.CollectError as e:
        print(f"수집 실패: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

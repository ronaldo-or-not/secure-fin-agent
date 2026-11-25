"""[내부망] 반입한 FRED 원본을 서비스가 쓰는 환율로 정제한다.

- USD: DEXKOUS (1달러당 원화) 최근 유효 관측값
- JPY: DEXKOUS / DEXJPUS * 100 (100엔당 원화 교차환율). 두 시계열이 **같은 날짜**에 모두 유효한 값만 쓴다
  (날짜가 다른 값끼리 나누면 존재하지 않는 환율이 된다)
- FRED 결측 표기 "." 는 건너뛴다. 유효 관측이 없으면 실패한다 (0이나 이전 값으로 채우지 않음)

    python -m secure_fin_agent.ingest.fx data/inbox/fred/20261125 data/processed/fx_fred.json
"""
from __future__ import annotations

import json
import sys
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path


class FxBuildError(Exception):
    pass


def _valid_series(path: Path) -> dict[str, Decimal]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out = {}
    for obs in data["observations"]:
        try:
            value = Decimal(obs["value"])
        except InvalidOperation:
            continue  # "." 등 결측
        if value.is_finite() and value > 0:
            out[obs["date"]] = value
    return out


def build(fred_dir: Path) -> dict:
    krw = _valid_series(Path(fred_dir) / "DEXKOUS.json")
    jpy = _valid_series(Path(fred_dir) / "DEXJPUS.json")
    if not krw:
        raise FxBuildError("DEXKOUS 유효 관측값 없음")
    usd_date = max(krw)
    common = sorted(set(krw) & set(jpy))
    if not common:
        raise FxBuildError("DEXKOUS·DEXJPUS가 함께 유효한 날짜가 없음")
    jpy_date = common[-1]
    cross = (krw[jpy_date] / jpy[jpy_date] * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
    return {
        "_source": "FRED (Federal Reserve Bank of St. Louis) DEXKOUS, DEXJPUS",
        "USD": {"unit": 1, "decimals": 2, "fred": str(krw[usd_date]), "date": usd_date},
        "JPY": {"unit": 100, "decimals": 0, "fred_cross": str(cross), "date": jpy_date,
                "derivation": "DEXKOUS / DEXJPUS * 100"},
    }


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    try:
        result = build(Path(argv[0]))
    except FxBuildError as e:
        print(f"정제 실패: {e}", file=sys.stderr)
        return 1
    out = Path(argv[1])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"USD {result['USD']['fred']} ({result['USD']['date']}), "
          f"JPY 100엔 {result['JPY']['fred_cross']} ({result['JPY']['date']}) → {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

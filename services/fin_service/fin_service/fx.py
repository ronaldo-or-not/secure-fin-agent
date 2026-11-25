"""환율 조회: 여러 기관의 고시 환율을 받아 중간값을 쓴다.

데이터는 수집망에서 받아 반입한다 (예: FRED DEXKOUS = 원/달러). FRED는 휴일 등 관측값이 없는 날을
"." 으로 표기하므로 누락으로 처리한다.

방어 규칙
- 누락·형식 오류·0 이하 값은 계산에서 **제외**한다. 0으로 채우지 않는다.
- 유효한 출처가 min_sources 곳 미만이면 환율을 내지 않는다 (송금 차단 + 운영 알림).
  출처가 하나뿐이면 그 값이 틀려도 걸러낼 방법이 없기 때문이다.
"""
from __future__ import annotations

import json
import statistics
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

MISSING_VALUES = {None, "", "."}


class FxRateUnavailable(Exception):
    """환율이 없거나 신뢰할 수 없음. 해외송금을 진행하면 안 된다."""


@dataclass(frozen=True)
class Quote:
    currency: str
    rate: Decimal        # unit 외화당 원화 (예: JPY는 100엔당)
    unit: int            # 고시 단위 (USD 1, JPY 100)
    decimals: int        # 외화 금액의 최소 단위 자릿수 (USD 2 = 센트, JPY 0 = 엔)
    sources_used: int


def _parse(raw: object) -> Decimal | None:
    """유효한 양수 환율이면 Decimal, 아니면 None."""
    if raw in MISSING_VALUES:
        return None
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    return value if value.is_finite() and value > 0 else None


class FxRates:
    def __init__(self, path: Path, min_sources: int = 2):
        self._path = Path(path)
        self._data: dict | None = None
        self.min_sources = min_sources

    def _load(self) -> dict:
        if self._data is None:
            self._data = json.loads(self._path.read_text(encoding="utf-8"))
        return self._data

    def quote(self, currency: str) -> Quote:
        entry = self._load().get(currency)
        if not entry:
            raise FxRateUnavailable(f"{currency} 환율 정보 없음")
        parsed = [_parse(v) for v in entry.get("sources", {}).values()]
        valid = [v for v in parsed if v is not None]
        if len(valid) < self.min_sources:
            raise FxRateUnavailable(
                f"{currency} 유효한 환율 출처 {len(valid)}곳 (전체 {len(parsed)}곳, 최소 {self.min_sources}곳 필요)")
        # 고시 단위·자릿수는 기본값을 두지 않는다. JPY(100엔 기준)에 unit이 빠졌는데 1로 채우면
        # 환율이 100배 틀어진다 (뮤테이션 테스트로 발견한 공백).
        try:
            unit, decimals = int(entry["unit"]), int(entry["decimals"])
        except (KeyError, TypeError, ValueError) as e:
            raise FxRateUnavailable(f"{currency} 고시 단위(unit)·자릿수(decimals) 정보 없음 또는 오류") from e
        if unit <= 0 or decimals < 0:
            raise FxRateUnavailable(f"{currency} 고시 단위·자릿수 값 오류: unit={unit}, decimals={decimals}")
        return Quote(currency, statistics.median(valid), unit, decimals, len(valid))

    def rate(self, currency: str) -> Decimal:
        return self.quote(currency).rate

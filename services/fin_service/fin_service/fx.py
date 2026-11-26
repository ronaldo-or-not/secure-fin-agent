"""환율 조회: 여러 기관의 고시 환율을 받아 중간값을 쓴다.

데이터는 수집망에서 받아 반입한다 (예: FRED DEXKOUS = 원/달러). FRED는 휴일 등 관측값이 없는 날을
"." 으로 표기하므로 누락으로 처리한다.

방어 규칙
- 누락·형식 오류·0 이하 값은 계산에서 **제외**한다. 0으로 채우지 않는다.
- 유효한 출처가 min_sources 곳 미만이면 환율을 내지 않는다 (송금 차단 + 운영 알림).
  출처가 하나뿐이면 그 값이 틀려도 걸러낼 방법이 없기 때문이다.
- 출처 간 합의: 중간값에서 max_deviation(기본 1%) 이내인 출처가 min_sources 곳 이상이면서 과반이어야 한다.
  출처가 2곳이면 중간값은 두 값의 평균이라 한 곳이 틀린 값을 걸러내지 못한다. 누가 맞는지 판단할 수 없으면 내지 않는다.
- 범위 가드: 통화별 허용 범위(설정)를 벗어나면 내지 않는다. 모든 출처가 같은 단위 오류(예: 100엔 기준을
  1엔 기준으로 입력)를 내면 합의 검사로는 못 잡기 때문이다. 시세 급변 감지(직전 고시 대비 변동폭)는 아직 없다.
"""
from __future__ import annotations

import json
import statistics
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fin_service.logging_utils import log_event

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
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)) or raw in MISSING_VALUES:
        return None  # 목록·사전 같은 값은 무효 출처로 제외
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        return None
    return value if value.is_finite() and value > 0 else None


class FxRates:
    def __init__(self, path: Path, min_sources: int = 2, max_deviation: Decimal = Decimal("0.01"),
                 bounds: dict[str, tuple[Decimal, Decimal]] | None = None):
        self._path = Path(path)
        self._data: dict | None = None
        self.min_sources = min_sources
        self.max_deviation = max_deviation
        self.bounds = bounds or {}

    def _load(self) -> dict:
        if self._data is None:
            self._data = json.loads(self._path.read_text(encoding="utf-8"))
        return self._data

    def quote(self, currency: str) -> Quote:
        entry = self._load().get(currency)
        if not isinstance(entry, dict) or not entry:
            raise FxRateUnavailable(f"{currency} 환율 정보 없음 또는 형식 오류")
        sources = entry.get("sources", {})
        if not isinstance(sources, dict):
            raise FxRateUnavailable(f"{currency} 출처 목록(sources) 형식 오류")
        parsed = [_parse(v) for v in sources.values()]
        valid = [v for v in parsed if v is not None]
        if len(valid) < self.min_sources:
            raise FxRateUnavailable(
                f"{currency} 유효한 환율 출처 {len(valid)}곳 (전체 {len(parsed)}곳, 최소 {self.min_sources}곳 필요)")
        # 고시 단위·자릿수는 기본값을 두지 않는다. JPY(100엔 기준)에 unit이 빠졌는데 1로 채우면
        # 환율이 100배 틀어진다.
        unit, decimals = entry.get("unit"), entry.get("decimals")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (unit, decimals)):
            # 1.5 → 1 같은 조용한 변환을 막기 위해 int()로 바꾸지 않고 정수만 받는다
            raise FxRateUnavailable(f"{currency} 고시 단위(unit)·자릿수(decimals) 정보 없음 또는 오류")
        if unit <= 0 or not 0 <= decimals <= 4:
            raise FxRateUnavailable(f"{currency} 고시 단위·자릿수 값 오류: unit={unit}, decimals={decimals}")

        rate = statistics.median(valid)
        agreeing = [v for v in valid if abs(v - rate) <= rate * self.max_deviation]
        if len(agreeing) < self.min_sources or len(agreeing) * 2 <= len(valid):
            raise FxRateUnavailable(
                f"{currency} 출처 간 합의 실패: 중간값 {rate}에서 {self.max_deviation:%} 이내 {len(agreeing)}곳 "
                f"/ 유효 {len(valid)}곳 (최소 {self.min_sources}곳이면서 과반 필요)")
        if len(agreeing) < len(valid):
            log_event("fx_source_outlier", currency=currency, median=str(rate),
                      outliers=[str(v) for v in valid if v not in agreeing])
        if currency in self.bounds:
            low, high = self.bounds[currency]
            if not low <= rate <= high:
                raise FxRateUnavailable(f"{currency} 환율 {rate}이 허용 범위 {low}~{high}를 벗어남 (단위 오류 의심)")
        return Quote(currency, rate, unit, decimals, len(valid))

    def rate(self, currency: str) -> Decimal:
        return self.quote(currency).rate

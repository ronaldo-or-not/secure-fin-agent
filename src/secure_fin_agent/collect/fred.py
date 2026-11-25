"""[수집망] FRED 거시경제 시계열 수집. (Day 2)

- https://api.stlouisfed.org/fred/series/observations?series_id={id}&api_key={key}&file_type=json
"""
from __future__ import annotations

from pathlib import Path


def collect_series(series_ids: list[str], out_dir: Path) -> list[Path]:
    """시계열별 관측값을 원본 JSON으로 저장."""
    raise NotImplementedError("Day 2")

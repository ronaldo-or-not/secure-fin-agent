"""[수집망] OpenDART 재무·공시 수집. (Day 2)

- 고유번호: https://opendart.fss.or.kr/api/corpCode.xml (zip)
- 단일회사 전체 재무제표: https://opendart.fss.or.kr/api/fnlttSinglAcntAll.json
- 공시 목록: https://opendart.fss.or.kr/api/list.json
"""
from __future__ import annotations

from pathlib import Path


def map_corp_codes(stock_codes: list[str], out_dir: Path) -> dict[str, str]:
    """종목코드 → DART 고유번호(corp_code)."""
    raise NotImplementedError("Day 2")


def collect_financials(corp_codes: dict[str, str], years: list[int], out_dir: Path) -> list[Path]:
    """연도별 사업보고서 기준 전체 재무제표를 원본 JSON으로 저장."""
    raise NotImplementedError("Day 2")

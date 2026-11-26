"""[수집망] FRED(미국 세인트루이스 연준) 환율 시계열 수집.

- DEXKOUS: 1달러당 원화
- DEXJPUS: 1달러당 엔화  → 100엔당 원화 = DEXKOUS / DEXJPUS * 100 (교차환율, 내부망 정제 단계에서 계산)

FRED는 휴일 등 관측값이 없는 날을 "." 으로 준다. 수집 단계에서는 원본 그대로 저장한다.
API 키는 요청 파라미터에만 쓰고 저장·로그·예외 메시지에 남기지 않는다.
"""
from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from secure_fin_agent.collect.law import CollectError

URL = "https://api.stlouisfed.org/fred/series/observations"


def collect_series(series_ids: list[str], api_key: str, out_dir: Path, days: int = 90) -> list[Path]:
    if not api_key:
        raise CollectError("FRED_API_KEY가 비어 있음 (.env 확인)")
    out_dir.mkdir(parents=True, exist_ok=True)
    start = (date.today() - timedelta(days=days)).isoformat()
    saved = []
    with httpx.Client(headers={"User-Agent": "secure-fin-agent-collector"}) as client:
        for sid in series_ids:
            try:
                r = client.get(URL, params={"series_id": sid, "api_key": api_key, "file_type": "json",
                                            "observation_start": start}, timeout=30)
                r.raise_for_status()
            except httpx.HTTPError as e:
                raise CollectError(f"FRED {sid} 요청 실패 ({type(e).__name__})") from None
            data = r.json()
            if "observations" not in data:
                # 서버 오류 문구가 요청값(키)을 되풀이할 수 있으므로 키를 가린 뒤 남긴다
                detail = str(data.get("error_message", "")).replace(api_key, "***")[:100]
                raise CollectError(f"FRED {sid} 응답 형식 오류: {detail}")
            record = {"series_id": sid, "fetched_at": datetime.now(UTC).isoformat(),
                      "source": "FRED, Federal Reserve Bank of St. Louis", "observations": data["observations"]}
            path = out_dir / f"{sid}.json"
            path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            saved.append(path)
            time.sleep(0.5)
    return saved

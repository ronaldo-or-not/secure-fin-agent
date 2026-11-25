"""[수집망] 국가법령정보 공동활용 Open API로 법령·행정규칙 현행 원문을 수집한다.

- 목록 검색: /DRF/lawSearch.do (target=law | admrul)
- 본문 조회: /DRF/lawService.do (법령은 MST=법령일련번호, 행정규칙은 ID=행정규칙일련번호)

원문 XML은 손대지 않고 저장하고(정제는 내부망에서), 시행일·공포일·발령번호는 메타 JSON으로 함께 남긴다.
API 키(OC)는 요청 파라미터에만 쓰고, 파일·로그·예외 메시지 어디에도 남기지 않는다.
"""
from __future__ import annotations

import json
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

BASE = "https://www.law.go.kr/DRF"


class CollectError(Exception):
    """수집 실패. 메시지에 API 키가 들어간 URL을 넣지 않는다."""


@dataclass(frozen=True)
class LawMeta:
    name: str
    target: str            # law | admrul
    serial: str            # 법령일련번호 또는 행정규칙일련번호
    effective_date: str    # 시행일자 YYYYMMDD
    promulgated: str       # 공포일자 또는 발령일자
    number: str            # 공포번호 또는 발령번호
    fetched_at: str
    source: str = "국가법령정보센터 Open API (www.law.go.kr)"


def _get(client: httpx.Client, path: str, params: dict, retries: int = 3) -> bytes:
    for attempt in range(1, retries + 1):
        try:
            r = client.get(f"{BASE}/{path}", params=params, timeout=60)
            r.raise_for_status()
            return r.content
        except httpx.HTTPError as e:
            if attempt == retries:
                # str(e) 에는 OC가 포함된 URL이 들어갈 수 있으므로 예외 종류만 남긴다
                raise CollectError(f"{path} 요청 실패 ({type(e).__name__}, {attempt}회 시도)") from None
            time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def find_current(client: httpx.Client, oc: str, name: str, target: str) -> LawMeta:
    """이름이 정확히 일치하는 현행 법령·행정규칙을 찾는다."""
    root = ET.fromstring(_get(client, "lawSearch.do", {"OC": oc, "target": target, "type": "XML", "query": name}))
    if target == "law":
        for item in root.iter("law"):
            if item.findtext("법령명한글") == name:
                return LawMeta(name, target, item.findtext("법령일련번호") or "", item.findtext("시행일자") or "",
                               item.findtext("공포일자") or "", item.findtext("공포번호") or "",
                               datetime.now(UTC).isoformat())
    else:
        for item in root.iter("admrul"):
            if item.findtext("행정규칙명") == name and item.findtext("현행연혁구분") == "현행":
                return LawMeta(name, target, item.findtext("행정규칙일련번호") or "", item.findtext("시행일자") or "",
                               item.findtext("발령일자") or "", item.findtext("발령번호") or "",
                               datetime.now(UTC).isoformat())
    raise CollectError(f"현행 {name}을(를) 찾지 못함 (target={target})")


def fetch_body(client: httpx.Client, oc: str, meta: LawMeta) -> bytes:
    key = "MST" if meta.target == "law" else "ID"
    body = _get(client, "lawService.do", {"OC": oc, "target": meta.target, "type": "XML", key: meta.serial})
    ET.fromstring(body)  # XML이 아니면(오류 페이지 등) 여기서 실패
    return body


def collect(names: list[str], target: str, oc: str, out_dir: Path, delay_s: float = 0.5) -> list[Path]:
    """법령명 목록을 받아 out_dir/<이름>.xml 과 <이름>.meta.json 으로 저장한다."""
    if not oc:
        raise CollectError("LAW_OC가 비어 있음 (.env 확인)")
    out_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    with httpx.Client(headers={"User-Agent": "secure-fin-agent-collector"}) as client:
        for name in names:
            meta = find_current(client, oc, name, target)
            body = fetch_body(client, oc, meta)
            stem = name.replace(" ", "_")
            (out_dir / f"{stem}.xml").write_bytes(body)
            (out_dir / f"{stem}.meta.json").write_text(json.dumps(asdict(meta), ensure_ascii=False, indent=2),
                                                       encoding="utf-8")
            saved.append(out_dir / f"{stem}.xml")
            time.sleep(delay_s)
    return saved

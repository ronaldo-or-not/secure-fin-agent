"""[수집망] 국가법령정보 Open API로 세법·금융규정 본문 수집. (Day 2)

- 목록 검색: https://www.law.go.kr/DRF/lawSearch.do?OC={LAW_OC}&target=law&type=XML&query={법령명}
- 본문 조회: https://www.law.go.kr/DRF/lawService.do?OC={LAW_OC}&target=law&type=XML&MST={법령일련번호}
- 행정규칙은 target=admrul
"""
from __future__ import annotations

from pathlib import Path


def collect_laws(names: list[str], out_dir: Path, *, target: str = "law") -> list[Path]:
    """법령명 목록을 받아 본문 XML을 out_dir에 저장하고 저장 경로를 돌려준다.

    시행일·공포일·법령ID는 파일명 또는 별도 메타 JSON으로 함께 남긴다.
    """
    raise NotImplementedError("Day 2")

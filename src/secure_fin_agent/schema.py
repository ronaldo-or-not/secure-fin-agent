"""모든 로더·파서가 공유하는 데이터 스키마."""
from __future__ import annotations

from datetime import date
from enum import Enum

from pydantic import BaseModel, Field


class SourceType(str, Enum):
    LAW = "law"                # 법률 (법인세법 등)
    ADMIN_RULE = "admin_rule"  # 행정규칙 (전자금융감독규정 등)
    DISCLOSURE = "disclosure"  # DART 공시·재무
    MACRO = "macro"            # FRED 거시지표
    RUNBOOK = "runbook"        # 장애 대응 절차
    POSTMORTEM = "postmortem"  # 과거 장애 보고서
    UPLOAD = "upload"          # 그 밖의 문서 (PDF·DOCX·XLSX·PPTX·이미지)


class Document(BaseModel):
    """형식과 관계없이 로더가 내놓는 공통 결과."""

    doc_id: str
    source_type: SourceType
    title: str
    text: str
    tables: list[list[list[str]]] = Field(default_factory=list)  # 표는 텍스트로 뭉개지 않고 따로 보관
    path: str | None = None
    metadata: dict = Field(default_factory=dict)
    access_level: int = 0  # 2주차 권한 통제: 사용자 등급 >= access_level 일 때만 검색됨


class Chunk(BaseModel):
    """검색 단위. 법령은 조 단위, 코드는 함수·메서드 단위, 문서는 섹션 단위로 나뉜다."""

    chunk_id: str
    doc_id: str
    text: str
    kind: str = "doc"               # code | doc | law
    title: str = ""
    law_name: str | None = None
    article: str | None = None      # "제55조", "제55조의2"
    paragraph: str | None = None    # "①"
    effective_date: date | None = None
    references: list[str] = Field(default_factory=list)  # 본문이 참조하는 조항
    access_level: int = 0

    @property
    def citation(self) -> str:
        parts = [p for p in (self.law_name, self.article, self.paragraph) if p]
        return " ".join(parts)

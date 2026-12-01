"""외부 LLM 호출 관문. LLM 호출 형식((노드, 메시지, 스키마) → LLMReply)을 그대로 유지하므로 그래프 코드는 바뀌지 않는다.

순서: 메시지 마스킹(비밀값이면 거부) → 외부 호출 → 응답 원문 복원 → JSON 다시 해석.
감사 기록에는 원값을 남기지 않는다: 전송한 글의 SHA-256, 종류별 대체 수, 거부 사유, 응답 모델, 토큰 수만 남긴다.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from secure_fin_agent.agent.llm import LLM, LLMReply
from secure_fin_agent.egress.masking import EgressBlocked, Masker

ROLES = ("system", "user", "assistant")


@dataclass
class ExternalReply(LLMReply):
    served_model: str | None = None    # 응답을 실제로 만든 모델 (대체 모델로 넘어갔는지 확인용)


def _parse(raw: str) -> tuple[dict | None, str | None]:
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        return None, f"JSON 오류: {e}"
    return (parsed, None) if isinstance(parsed, dict) else (None, "JSON 객체가 아님")


def egress_llm(inner: LLM, masker: Masker, audit: Callable[[dict], None], *, provider: str, model: str) -> LLM:
    def call(node: str, messages: list[dict], schema: dict) -> LLMReply:
        entry: dict = {"ts": datetime.now(UTC).isoformat(timespec="seconds"), "node": node, "provider": provider,
                       "model": model}
        counts: Counter = Counter()
        try:
            if not isinstance(messages, list) or not all(
                    isinstance(m, dict) and m.get("role") in ROLES and isinstance(m.get("content"), str)
                    for m in messages):
                raise EgressBlocked("메시지 형식 오류 (role·content)")
            if not isinstance(schema, dict):
                raise EgressBlocked("스키마 형식 오류")
            schema_text = json.dumps(schema, ensure_ascii=False)
            masker.check_denied(schema_text)
            if masker.mask(schema_text)[0] != schema_text:   # 스키마는 마스킹하지 않고 그대로 보내므로 개인정보가 있으면 거부
                raise EgressBlocked("스키마에 개인정보 형태")
            masked = []
            for m in messages:
                text, c = masker.mask(m["content"])
                counts.update(c)
                masked.append({"role": m["role"], "content": text})
        except EgressBlocked as e:
            entry.update(blocked=str(e), sent=False)
            audit(entry)
            raise
        entry["outbound_sha256"] = hashlib.sha256(json.dumps(masked, ensure_ascii=False).encode()).hexdigest()
        entry["masked"] = {k: v for k, v in sorted(counts.items()) if v}
        entry["sent"] = True
        try:
            reply = inner(node, masked, schema)
        except Exception as e:
            entry["error"] = f"호출 실패: {type(e).__name__}"   # 보낸 뒤 실패해도 감사 기록은 남긴다
            audit(entry)
            raise
        raw = masker.unmask(reply.raw or "", json_string=True)   # 응답 원문은 JSON 문서
        parsed, error = _parse(raw) if reply.error is None or reply.error.startswith("JSON") else (None, reply.error)
        entry.update(served_model=getattr(reply, "served_model", None), error=error, done_reason=reply.done_reason,
                     prompt_tokens=reply.prompt_tokens, output_tokens=reply.output_tokens, latency_s=reply.latency_s)
        audit(entry)
        return replace(reply, raw=raw, parsed=parsed, error=error)
    return call


def jsonl_audit(path) -> Callable[[dict], None]:
    from pathlib import Path
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)

    def write(entry: dict) -> None:
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return write

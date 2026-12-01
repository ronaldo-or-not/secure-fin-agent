"""Claude(Anthropic 공식 SDK) LLM 어댑터. 그래프가 쓰는 LLM 호출 형식을 그대로 따른다.

- 구조화 출력: 노드 스키마를 output_config.format(json_schema)로 보낸다. API가 받지 않는 제약(maxLength·maxItems 등)은
  빼고, 모든 객체에 additionalProperties: false를 붙인다 (to_strict_schema).
- 거부(stop_reason refusal)는 error로, 출력 상한(max_tokens)은 done_reason "length"로 옮겨 Ollama 결과와 같은 칸에 기록한다.
- 서버 측 대체 모델(fallbacks)은 기본으로 켜고, 응답을 만든 모델을 served_model에 남긴다. 측정에서는 요청 모델과 다른 행을 표시한다.
- SDK는 선택 의존성(`external`)이다. 폐쇄망 설치에는 들어가지 않는다.
"""
from __future__ import annotations

import time

from secure_fin_agent.agent.llm import LLM
from secure_fin_agent.egress.gateway import ExternalReply, _parse

DEFAULT_MODEL = "claude-opus-5-5"
# 비용 상한 계산용 단가 (USD / 100만 토큰, 입력·출력). claude-api 스킬의 가격표(2026-11-03 기준)에서 옮겼다.
PRICES = {"claude-opus-5-5": (4.00, 20.00), "claude-sonnet-5-5": (2.00, 10.00), "claude-haiku-5-5": (0.10, 0.50)}
FALLBACK_BETA = "server-side-fallback-2026-07-01"
UNSUPPORTED_KEYS = {"maxLength", "minLength", "maxItems", "minItems", "minimum", "maximum", "multipleOf", "pattern",
                    "exclusiveMinimum", "exclusiveMaximum", "uniqueItems"}


def to_strict_schema(schema: dict) -> dict:
    """구조화 출력이 받는 스키마로 바꾼다. 원본은 바꾸지 않는다."""
    if not isinstance(schema, dict):
        return schema
    out = {k: to_strict_schema(v) if isinstance(v, dict) else
           ([to_strict_schema(x) for x in v] if isinstance(v, list) and k in ("anyOf", "allOf") else v)
           for k, v in schema.items() if k not in UNSUPPORTED_KEYS}
    if "properties" in out:
        out["properties"] = {k: to_strict_schema(v) for k, v in schema["properties"].items()}
    if out.get("type") == "object":
        out["additionalProperties"] = False
        out.setdefault("required", list(out.get("properties", {})))
    return out


def claude(model: str = DEFAULT_MODEL, *, client=None, effort: str = "medium", max_tokens: int = 16000,
           fallbacks: bool = True) -> LLM:
    if client is None:
        import anthropic  # 선택 의존성: uv sync --extra external
        client = anthropic.Anthropic()   # 키는 환경변수 ANTHROPIC_API_KEY (Mac의 .env에서만 읽는다)

    def call(node: str, messages: list[dict], schema: dict) -> ExternalReply:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        convo = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]
        kwargs = {"model": model, "max_tokens": max_tokens, "system": system, "messages": convo,
                  "output_config": {"effort": effort,
                                    "format": {"type": "json_schema", "schema": to_strict_schema(schema)}}}
        start = time.perf_counter()
        if fallbacks:
            resp = client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **kwargs)
        else:
            resp = client.messages.create(**kwargs)
        latency = round(time.perf_counter() - start, 2)
        u = resp.usage
        prompt_tokens = (u.input_tokens or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0) + \
            (getattr(u, "cache_read_input_tokens", 0) or 0)
        served = getattr(resp, "model", None)
        if resp.stop_reason == "refusal":
            details = getattr(resp, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            return ExternalReply(None, "", latency, prompt_tokens, u.output_tokens or 0, f"거부(refusal): {category}",
                                 "refusal", served)
        raw = next((b.text for b in resp.content if getattr(b, "type", None) == "text"), "")
        parsed, error = _parse(raw)
        done = "length" if resp.stop_reason == "max_tokens" else resp.stop_reason
        return ExternalReply(parsed, raw, latency, prompt_tokens, u.output_tokens or 0, error, done, served)
    return call

"""LLM 호출. 노드마다 JSON 스키마를 주고 그 형식으로만 답하게 한다 (구조화 출력).

9B 모델의 자유로운 툴 호출에 기대지 않는다: 툴은 그래프(코드)가 정해진 순서로 부르고, LLM은 판단만 JSON으로 낸다.
그래서 가짜 LLM으로 그래프 분기를 그대로 시험할 수 있다.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

MODEL = "qwen3.5:9b"
NUM_CTX, NUM_PREDICT = 32768, 4096
OPTIONS = {"temperature": 0, "seed": 0, "num_ctx": NUM_CTX, "num_predict": NUM_PREDICT}


@dataclass
class LLMReply:
    parsed: dict | None
    raw: str
    latency_s: float
    prompt_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None
    done_reason: str | None = None   # Ollama 종료 이유 (length면 출력 상한에 걸려 잘림)


LLM = Callable[[str, list[dict], dict], LLMReply]  # (노드 이름, 메시지, 스키마) → 답


def ollama(host: str, model: str = MODEL, timeout: float = 900) -> LLM:
    def call(node: str, messages: list[dict], schema: dict) -> LLMReply:
        payload = {"model": model, "messages": messages, "stream": False, "format": schema, "options": OPTIONS,
                   "think": False}
        start = time.perf_counter()
        r = httpx.post(f"{host}/api/chat", json=payload, timeout=timeout)
        r.raise_for_status()
        body = r.json()
        raw = body["message"]["content"]
        try:
            parsed = json.loads(raw)
            error = None if isinstance(parsed, dict) else "JSON 객체가 아님"
        except json.JSONDecodeError as e:
            parsed, error = None, f"JSON 오류: {e}"
        return LLMReply(parsed if isinstance(parsed, dict) else None, raw, round(time.perf_counter() - start, 2),
                        body.get("prompt_eval_count") or 0, body.get("eval_count") or 0, error, body.get("done_reason"))
    return call


@dataclass
class ScriptedLLM:
    """테스트용 가짜 LLM. 노드 이름별로 미리 정한 답을 순서대로 돌려준다. 받은 메시지는 calls에 남긴다."""
    script: dict[str, list[dict | None]]
    calls: list[tuple[str, list[dict]]] = field(default_factory=list)

    def __call__(self, node: str, messages: list[dict], schema: dict) -> LLMReply:
        # 실제 LLM API가 요구하는 메시지 형식을 확인한다 (가짜가 보지 않으면 테스트도 보지 않는다: 뮤테이션 테스트에서
        # role/content 키를 바꿔도 모든 테스트가 통과했다)
        if [m.get("role") for m in messages] != ["system", "user"] or any(set(m) != {"role", "content"} or
                                                                          not m["content"] for m in messages):
            raise AssertionError(f"가짜 LLM: 메시지 형식 오류 {[sorted(m) for m in messages]}")
        self.calls.append((node, messages))
        answers = self.script.get(node) or []
        if not answers:
            raise AssertionError(f"가짜 LLM: {node} 답이 더 없음")
        ans = answers.pop(0) if len(answers) > 1 else answers[0]
        if ans is None:
            return LLMReply(None, "", 0.0, error="JSON 오류: 가짜")
        return LLMReply(ans, json.dumps(ans, ensure_ascii=False), 0.0, 10, 5)

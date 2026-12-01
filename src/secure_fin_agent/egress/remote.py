"""[서버] Mac의 외부 LLM 관문을 Unix 소켓으로 부르는 LLM. 서버에는 API 키가 없다."""
from __future__ import annotations

import httpx

from secure_fin_agent.agent.llm import LLM
from secure_fin_agent.egress.gateway import ExternalReply


def remote_llm(socket_path: str, timeout: float = 900) -> LLM:
    client = httpx.Client(transport=httpx.HTTPTransport(uds=socket_path), base_url="http://egress", timeout=timeout)

    def call(node: str, messages: list[dict], schema: dict) -> ExternalReply:
        r = client.post("/call", json={"node": node, "messages": messages, "schema": schema})
        r.raise_for_status()   # 451(전송 거부)·429(호출 상한)는 예외로 올려 그래프가 실패 결과로 기록한다
        return ExternalReply(**r.json())
    return call

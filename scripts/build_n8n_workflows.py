#!/usr/bin/env python3
"""n8n 흐름 JSON 생성 (Day 12). Code 노드의 JavaScript는 n8n/code/*.js에 두고 여기서 넣는다.

JSON 안의 한 줄 문자열로 JavaScript를 고치면 검토·테스트가 어렵다 → JS 파일을 따로 두고 node로 테스트한다 (tests/test_n8n_flows.py).
생성된 n8n/workflows/*.json은 git에 올라가고, 테스트가 이 스크립트 출력과 같은지 확인한다.

    python scripts/build_n8n_workflows.py

비밀값은 넣지 않는다: 자격 증명은 이름(id)으로만 참조하고, 채널 id는 __MM_CHANNEL_ID__ (pipeline_setup.py가 가져올 때 바꿈).
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CODE = ROOT / "n8n" / "code"
OUT = ROOT / "n8n" / "workflows"
API = "http://api:8000"
MM = "http://mattermost:8065/api/v4"

CREDS = {
    "mm": {"httpHeaderAuth": {"id": "mmBotToken", "name": "Mattermost 봇 토큰"}},
    "api": {"httpHeaderAuth": {"id": "sfaApiToken", "name": "접수 API 토큰"}},
    "alert": {"httpHeaderAuth": {"id": "alertWebhookAuth", "name": "알림 웹훅 토큰"}},
    "result": {"httpHeaderAuth": {"id": "resultWebhookAuth", "name": "결과 웹훅 토큰"}},
}
FULL_RESPONSE = {"response": {"response": {"fullResponse": True, "neverError": True}}}


def _id(workflow: str, name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"sfa/{workflow}/{name}"))  # 다시 만들어도 같은 id (diff가 작게)


def webhook(wf: str, name: str, path: str, cred: str | None, respond: str, x: int) -> dict:
    params = {"httpMethod": "POST", "path": path, "responseMode": respond, "options": {}}
    node = {"parameters": params, "name": name, "type": "n8n-nodes-base.webhook", "typeVersion": 2,
            "position": [x, 0], "webhookId": _id(wf, "webhook:" + path)}
    if cred:
        params["authentication"] = "headerAuth"
        node["credentials"] = CREDS[cred]
    return node


def code(name: str, file: str, x: int, y: int = 0) -> dict:
    return {"parameters": {"jsCode": (CODE / file).read_text(encoding="utf-8")}, "name": name,
            "type": "n8n-nodes-base.code", "typeVersion": 2, "position": [x, y]}


def http(name: str, method: str, url: str, cred: str, x: int, body: str | None = None, y: int = 0) -> dict:
    params = {"method": method, "url": url, "authentication": "genericCredentialType",
              "genericAuthType": "httpHeaderAuth", "options": FULL_RESPONSE if cred == "api" else {}}
    if body:
        params.update(sendBody=True, specifyBody="json", jsonBody=body)
    return {"parameters": params, "name": name, "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2,
            "position": [x, y], "credentials": CREDS[cred]}


def if_true(name: str, field: str, x: int) -> dict:
    return {"parameters": {"conditions": {
        "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict", "version": 2},
        "conditions": [{"id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"sfa/if/{name}")), "leftValue": f"={{{{ $json.{field} }}}}",
                        "rightValue": "", "operator": {"type": "boolean", "operation": "true", "singleValue": True}}],
        "combinator": "and"}, "options": {}},
        "name": name, "type": "n8n-nodes-base.if", "typeVersion": 2.2, "position": [x, 0]}


def respond(name: str, body: str, x: int, y: int = 0) -> dict:
    return {"parameters": {"respondWith": "json", "responseBody": body, "options": {}}, "name": name,
            "type": "n8n-nodes-base.respondToWebhook", "typeVersion": 1.1, "position": [x, y]}


def link(*pairs: tuple[str, str] | tuple[str, str, int]) -> dict:
    conns: dict = {}
    for pair in pairs:
        src, dst, out = (*pair, 0) if len(pair) == 2 else pair
        outs = conns.setdefault(src, {"main": []})["main"]
        while len(outs) <= out:
            outs.append([])
        outs[out].append({"node": dst, "type": "main", "index": 0})
    return conns


def workflow(wf_id: str, name: str, nodes: list[dict], connections: dict, keep_data: bool = True) -> dict:
    for n in nodes:
        n["id"] = _id(wf_id, n["name"])
    # 버튼 토큰이 오가는 흐름(결과 알림·버튼 처리)은 실행 데이터를 저장하지 않는다: 저장하면 n8n DB에 토큰이 평문으로 남는다 (Day 12 검토)
    save = "all" if keep_data else "none"
    return {"id": wf_id, "name": name, "nodes": nodes, "connections": connections,
            "settings": {"executionOrder": "v1", "saveDataSuccessExecution": save, "saveDataErrorExecution": save},
            "active": False}


def intake() -> dict:
    wf = "sfaIncidentIntake"
    return workflow(wf, "장애 접수: 알림 → 심각도·중복 필터 → 정보 보강 → 접수 API", [
        webhook(wf, "알림 받기", "alert", "alert", "responseNode", 0),
        code("심각도·중복 필터", "intake_filter.js", 220),
        if_true("접수할 알림?", "forward", 440),
        code("정보 보강", "intake_enrich.js", 660),
        http("접수 API", "POST", f"{API}/incidents", "api", 880, "={{ JSON.stringify($json.incident) }}"),
        respond("접수 결과 응답", "={{ JSON.stringify({ forwarded: true, status: $json.statusCode, api: $json.body }) }}", 1100),
        respond("걸러짐 응답", "={{ JSON.stringify({ forwarded: false, reason: $json.reason }) }}", 660, 200),
    ], link(("알림 받기", "심각도·중복 필터"), ("심각도·중복 필터", "접수할 알림?"), ("접수할 알림?", "정보 보강", 0),
            ("접수할 알림?", "걸러짐 응답", 1), ("정보 보강", "접수 API"), ("접수 API", "접수 결과 응답")))


def result() -> dict:
    wf = "sfaIncidentResult"
    return workflow(wf, "결과 알림: Agent 결과 → 메신저 승인 요청", [
        # 메신저 게시가 끝난 뒤 응답한다: 먼저 200을 주면 게시가 실패해도 실행기가 '알림 보냄'으로 기록했다 (Day 12 검토)
        webhook(wf, "결과 받기", "incident-result", "result", "lastNode", 0),
        code("메시지 만들기", "result_message.js", 220),
        http("메신저에 보내기", "POST", f"{MM}/posts", "mm", 440, "={{ JSON.stringify($json) }}"),
    ], link(("결과 받기", "메시지 만들기"), ("메시지 만들기", "메신저에 보내기")), keep_data=False)


def action() -> dict:
    wf = "sfaIncidentAction"
    # Mattermost 버튼 콜백에는 헤더를 넣을 수 없다 → 웹훅 인증 대신 버튼 토큰(접수 API가 확인)과 형식 확인
    return workflow(wf, "버튼 처리: 메신저 버튼 → 접수 API (검증·승인·반려)", [
        webhook(wf, "버튼 콜백", "incident-action", None, "responseNode", 0),
        code("콜백 형식 확인", "action_check.js", 220),
        if_true("형식 맞음?", "valid", 440),
        http("접수 API 버튼 처리", "POST", f"={API}/incidents/{{{{ $json.id }}}}/action", "api", 660,
             "={{ JSON.stringify($json.call) }}"),
        http("원래 메시지 읽기", "GET", f"={MM}/posts/{{{{ $('콜백 형식 확인').first().json.post_id }}}}", "mm", 880),
        code("응답 만들기", "action_response.js", 1100),
        respond("버튼 응답", "={{ JSON.stringify($json) }}", 1320),
        respond("형식 오류 응답", '={{ JSON.stringify({ ephemeral_text: "버튼 요청 형식이 맞지 않음" }) }}', 660, 200),
    ], link(("버튼 콜백", "콜백 형식 확인"), ("콜백 형식 확인", "형식 맞음?"), ("형식 맞음?", "접수 API 버튼 처리", 0),
            ("형식 맞음?", "형식 오류 응답", 1), ("접수 API 버튼 처리", "원래 메시지 읽기"),
            ("원래 메시지 읽기", "응답 만들기"), ("응답 만들기", "버튼 응답")), keep_data=False)


FLOWS = {"incident-intake.json": intake, "incident-result.json": result, "incident-action.json": action}


def render() -> dict[str, str]:
    return {name: json.dumps(fn(), ensure_ascii=False, indent=2) + "\n" for name, fn in FLOWS.items()}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, text in render().items():
        (OUT / name).write_text(text, encoding="utf-8")
        print("생성:", (OUT / name).relative_to(ROOT))


if __name__ == "__main__":
    main()

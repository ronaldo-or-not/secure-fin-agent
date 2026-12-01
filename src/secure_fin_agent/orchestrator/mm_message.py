"""Mattermost 승인 요청 메시지와 버튼 응답 (Day 19, n8n/code/result_message.js·action_response.js를 옮김).

왜 n8n에서 옮겼나: n8n이 결과 메시지를 만들면 버튼 토큰을 보고, 버튼 콜백을 옮기면서 누른 사람 id를 정한다.
n8n이 장악되면 역할 있는 사람의 id로 결정을 만들 수 있었다 (Mattermost 버튼 콜백에는 서명이 없다).
지금은 실행기가 메시지를 직접 올리고(n8n은 토큰을 보지 못함), 버튼 콜백은 Mattermost가 내부망에서 접수 API로 바로 보낸다.
누른 사람 id는 Mattermost 서버가 채운 값이다.
"""
from __future__ import annotations

import re

from secure_fin_agent.orchestrator import action_token
from secure_fin_agent.orchestrator.states import State

CALLBACK = "http://api:8000/incidents/{id}/mattermost"   # Mattermost 컨테이너에서 본 접수 API (접수 API는 이 경로를 Mattermost IP에서만 받음)


def message(incident: dict, secret: str, result_raw: str | None = None) -> dict:
    """메시지에 쓰는 요약 (접수 API 안에서만 만든다). 검증 대기면 1단계 버튼 토큰을 넣는다 (결과 원문 해시에 묶임)."""
    p, result = incident["payload"], dict(incident.get("result") or {})
    if incident["state"] == State.FAILED.value and not result.get("stop_reason"):
        # 워커 시도 상한 초과처럼 결과 없이 실패한 경우: 이력의 마지막 '실패' 전이 메모를 사유로 (Day 12 검토: "사유 없음"으로 표시됨)
        result["stop_reason"] = next((h["note"] for h in reversed(incident.get("history", [])) if h.get("to") == "failed"),
                                     None)
    out = {"id": incident["id"], "state": incident["state"], "service": p.get("service"),
           "endpoint": p.get("endpoint"), "severity": p.get("severity"), "message": p.get("message"),
           "team": (p.get("details") or {}).get("team"), "duplicates": incident.get("duplicates", 0), "result": result}
    if incident["state"] == State.AWAITING_VERIFICATION.value:
        out["token"] = action_token.sign(secret, incident["id"], incident["state"], result_raw)
    return out


def plain(s) -> str:
    """바깥에서 온 글(알림 문구·LLM 설명): 줄바꿈으로 가짜 줄을 만들거나 @channel 멘션을 걸지 못하게 (result_message.js와 같음)."""
    return re.sub(r"[\r\n]+", " ", str(s or "")).replace("@", "@\u200b")


def md(s) -> str:
    """경고 문구(diff 파일 경로 포함): 링크·코드·제목 같은 마크다운 문자도 이스케이프."""
    return re.sub(r"([\\`*_\[\]()#<>|~])", r"\\\1", plain(s))


def fence(s) -> str:
    return str(s or "").replace("```", "'''")


def _button(incident_id: str, action: str, name: str, style: str, token: str) -> dict:
    return {"id": action, "name": name, "style": style,
            "integration": {"url": CALLBACK.format(id=incident_id), "context": {"id": incident_id, "action": action, "token": token}}}


def body_text(b: dict) -> str:
    """message()의 결과 → 메시지 본문."""
    r = b.get("result") or {}
    # 헤더 필드도 바깥에서 온 값이다 (알림을 보내는 쪽이 정함): 줄바꿈·멘션·링크·코드 펜스를 막는다 (Day 19 검토 2-5, n8n JS 때부터의 문제)
    lines = [f"#### [장애 {md(b['id'])}] {md(b.get('severity'))} · {md(b.get('service'))} {md(b.get('endpoint'))}",
             f"> {plain(b.get('message'))}",
             f"담당: {md(b.get('team') or '미지정')} · 같은 알림 {md(b.get('duplicates') or 0)}회 더", ""]
    if b.get("state") == "failed":
        lines.append(f"**Agent가 수정안을 찾지 못함** ({plain(r.get('stop_reason')) or '사유 없음'}) → 담당 팀이 직접 처리")
        return "\n".join(lines)
    if r.get("weak_evidence"):
        lines += [":warning: **근거 약함**: 유효한 재현 테스트 없이 기존 테스트만 통과한 수정안", ""]
    for w in (r.get("warnings") or [])[:10]:
        lines.append(f":rotating_light: **수정안 경고**: {md(w)}")
    denied = r.get("policy_denied") or []
    if denied:
        lines.append(f":no_entry: **정책 거부 {len(denied)}회** (Agent가 시도했으나 실행 전 차단): "
                     + ", ".join(plain(f"{d.get('tool')}/{d.get('rule')}") for d in denied[:5]))
    if r.get("warnings") or denied:
        lines.append("")
    rc, t, ev = r.get("root_cause") or {}, r.get("test_result") or {}, r.get("evidence") or {}
    lines += [f"**원인**: `{plain(rc.get('file')).replace('`', '')}` · `{plain(rc.get('function')).replace('`', '')}`",
              plain(r.get("explanation")),
              (f"**테스트**: {plain(t.get('summary') or t.get('status'))} · 재현 테스트 {'유효' if r.get('repro_valid') else '없음'}"
               f" · 수정 시도 {r.get('attempts')}회"),
              f"**근거**: 코드 {plain(', '.join(ev.get('code') or []))} · 문서 {plain(', '.join(ev.get('knowledge') or []))}",
              "```diff", fence(r.get("diff")), "```"]
    if r.get("diff_truncated"):
        lines.append("(diff 일부만 표시)")
    return "\n".join(lines)


def safe_text(b: dict) -> str:
    """형식이 깨진 결과(예: root_cause가 문자열)로 본문을 만들지 못해도 메시지·버튼은 나가게 한다 (Day 19 검토 2-3:
    결정을 커밋한 뒤 본문 구성 예외로 500 → 2단계 버튼이 사라졌다)."""
    try:
        return body_text(b)
    except Exception:  # noqa: BLE001
        return f"#### [장애 {md(b.get('id'))}] 결과 형식 오류로 본문을 만들지 못함 — 원문은 접수 API 기록에서 확인"


def post(b: dict, channel_id: str) -> dict:
    """처음 올리는 메시지 (1단계 버튼: 검증·반려). 토큰이 없으면(실패 알림) 버튼 없음."""
    token = b.get("token")
    actions = [_button(b["id"], "verify", "검증 완료", "primary", token), _button(b["id"], "reject", "반려", "danger", token)] if token else []
    return {"channel_id": channel_id, "message": safe_text(b),
            "props": {"attachments": [{"text": "1단계: 검증자가 원인·diff·테스트를 확인" if token else "", "actions": actions}]}}


LABEL = {"awaiting_approval": ":white_check_mark: 검증 완료 ({who}) → 2단계: 책임자 승인 (검증자와 다른 사람)",
         "approved": ":white_check_mark: 승인 ({who}) → 반영은 별도 배포 단계",
         "rejected": ":x: 반려 ({who})"}


def decision_log(history: list[dict]) -> str:
    """메신저 버튼으로 내린 결정만 이력에서 다시 만든다 (원래 메시지를 읽지 않아도 같은 기록. 봇 토큰이 접수 API에 필요 없음)."""
    out = []
    for h in history:
        if str(h.get("actor") or "").startswith("mattermost:") and h.get("to") in LABEL and h.get("from") != h.get("to"):
            who = re.sub(r"^메신저 버튼 \((.*)\)$", r"\1", str(h.get("note") or "")) or "?"
            out.append(LABEL[h["to"]].format(who=md(who)))
    return "\n".join(out)


def update(b: dict, incident: dict, next_token: str | None) -> dict:
    """버튼 처리 성공 → 같은 메시지의 버튼을 다음 단계로 (승인·반려) 또는 없앰."""
    actions = ([_button(incident["id"], "approve", "승인", "primary", next_token),
                _button(incident["id"], "reject", "반려", "danger", next_token)] if next_token else [])
    return {"update": {"message": safe_text(b), "props": {"attachments": [{"text": decision_log(incident.get("history") or []),
                                                                            "actions": actions}]}}}

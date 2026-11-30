"""메신저 버튼 토큰. 버튼을 누른 요청이 우리가 보낸 메시지에서 왔는지 확인한다 (Day 12).

n8n 웹훅 포트(11510)는 공용 서버의 다른 사용자도 접근할 수 있고, Mattermost 버튼 콜백에는 임의 헤더를 넣을 수 없다.
그래서 버튼마다 토큰을 넣는다: HMAC(ACTION_SECRET, "장애 id:상태").
- 상태가 토큰에 들어간다 → 검증 단계 버튼으로 승인할 수 없고, 상태가 바뀐 뒤 같은 버튼을 다시 눌러도 거부된다
- 비밀값은 실행기(토큰 발급)와 접수 API(확인)만 가진다. n8n은 토큰을 전달만 한다
- Mattermost는 버튼의 context를 사용자 화면으로 보내지 않는다 (서버에서 확인, docs/week2.md Day 12)
"""
from __future__ import annotations

import hashlib
import hmac

MIN_SECRET = 32


def sign(secret: str, incident_id: str, state: str) -> str:
    if len(secret) < MIN_SECRET:
        raise ValueError(f"ACTION_SECRET이 없거나 짧음 ({MIN_SECRET}자 이상)")
    return hmac.new(secret.encode(), f"{incident_id}:{state}".encode(), hashlib.sha256).hexdigest()


def verify(secret: str, incident_id: str, state: str, token: str) -> bool:
    return hmac.compare_digest(sign(secret, incident_id, state).encode(), (token or "").encode())

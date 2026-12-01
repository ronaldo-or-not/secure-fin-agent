"""[Mac] 외부 모드 연결 확인: 가짜 개인정보가 섞인 알림으로 실제 API를 1회 호출한다.

확인하는 것: SDK 요청 형식(구조화 출력·대체 모델 설정)이 받아들여지는지, 응답이 스키마대로 오는지,
전송한 글에 원값이 없는지(감사 기록의 대체 건수), 응답 모델·토큰 수.

    uv run python -m secure_fin_agent.egress.smoke --model claude-sonnet-5-5
"""
from __future__ import annotations

import argparse
import json
import time

from secure_fin_agent.config import PROJECT_ROOT
from secure_fin_agent.egress.claude import PRICES, claude
from secure_fin_agent.egress.gateway import egress_llm, jsonl_audit
from secure_fin_agent.egress.masking import Masker
from secure_fin_agent.egress.profile import deny_values_from

# 모든 값은 지어낸 것이다.
ALERT = ("[고객 민원] 고객(hong.gd@bank-corp.co.kr, 010-2345-6789)의 계좌 110-123-456789에서 이체 알림을 보냈는데 "
         "알림 본문의 계좌가 '***-***-**6789'처럼 끝 4자리만 보여야 하는데 '***-***-***789'로 끝 3자리만 보임. "
         "주민번호 900101-1234567 고객도 같은 증상.")
ORIGINALS = ("hong.gd@bank-corp.co.kr", "010-2345-6789", "110-123-456789", "900101-1234567")


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    from secure_fin_agent.agent.graph import ANALYZE_SCHEMA, SYSTEM

    p = argparse.ArgumentParser()
    p.add_argument("--model", default="claude-sonnet-5-5")
    p.add_argument("--effort", default="medium")
    args = p.parse_args(argv)
    env = PROJECT_ROOT / ".env"
    load_dotenv(env)
    audit_path = PROJECT_ROOT / "data" / "egress" / f"smoke-{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    inner = claude(args.model, effort=args.effort)
    sent: list = []

    def capture(node, messages, schema):   # 실제로 나가는 메시지를 확인용으로 잡아 둔다 (화면에는 찍지 않음)
        sent.append(messages)
        return inner(node, messages, schema)
    llm = egress_llm(capture, Masker(deny_values_from(env, PROJECT_ROOT / ".server.mk")), jsonl_audit(audit_path),
                     provider="anthropic", model=args.model)
    user = f"증상:\n{ALERT}\n\n코드 검색 결과 없음. 원인 후보와 읽을 파일을 JSON으로 답하세요."
    reply = llm("analyze", [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}], ANALYZE_SCHEMA)
    entry = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
    pin, pout = PRICES[args.model]
    print(json.dumps({
        "parsed_keys": sorted(reply.parsed) if reply.parsed else None, "error": reply.error,
        "done_reason": reply.done_reason, "served_model": reply.served_model,
        "prompt_tokens": reply.prompt_tokens, "output_tokens": reply.output_tokens, "latency_s": reply.latency_s,
        "usd": round((reply.prompt_tokens * pin + reply.output_tokens * pout) / 1e6, 5),
        "masked": entry.get("masked"),
        "outbound_has_original": any(o in json.dumps(sent, ensure_ascii=False) for o in ORIGINALS),
        "reply_mentions_original_account": "110-123-456789" in (reply.raw or ""),
    }, ensure_ascii=False, indent=1))
    print("감사 기록:", audit_path.relative_to(PROJECT_ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""[Mac] 외부 LLM 관문 프로세스. API 키·마스킹 대응표·감사 기록은 이 프로세스(Mac)에만 있다.

Agent는 bwrap 샌드박스가 있는 서버에서 돌고, LLM 호출만 SSH 역방향 Unix 소켓으로 이 프로세스에 보낸다.
서버 쪽 소켓은 권한 0700 디렉터리 안에 두어 같은 서버의 다른 계정이 이 관문(=크레딧)을 쓰지 못하게 한다.
전제: sshd의 StreamLocalBindMask 기본값(0177)·AllowStreamLocalForwarding 허용. 같은 계정의 프로세스와 root는 막지 못한다
(인증 없음). Agent가 만든 코드는 bwrap 안에서 홈을 가린 채 돌므로 소켓에 닿지 못한다 (mcp_server/sandbox.py).

    uv run --extra external python -m secure_fin_agent.egress.serve --socket <Mac 쪽 소켓 경로> [--model claude-opus-5-5]

요청: POST /call {"node", "messages", "schema"} → LLMReply 필드 + served_model.
"""
from __future__ import annotations

import argparse
import math
import os
import stat
import threading
from dataclasses import asdict
from pathlib import Path

from secure_fin_agent.config import PROJECT_ROOT
from secure_fin_agent.egress.gateway import jsonl_audit
from secure_fin_agent.egress.masking import EgressBlocked
from secure_fin_agent.egress.profile import account_names_from, build_llm, deny_values_from

AUDIT_DIR = PROJECT_ROOT / "data" / "egress"


def _positive_usd(v: str) -> float:
    x = float(v)
    if not (0 < x < math.inf):   # nan·0·음수·inf는 상한이 꺼지거나 항상 막히므로 받지 않는다
        raise argparse.ArgumentTypeError("비용 상한은 0보다 큰 유한한 값")
    return x


def make_app(llm, max_calls: int, max_usd: float, model: str, prices: dict[str, tuple[float, float]]):
    """max_calls: 호출 수 상한. max_usd: 누적 비용 상한 (응답 토큰 수 × 단가). 상한에 닿은 뒤의 호출은 보내지 않는다.
    호출은 잠금으로 한 번에 하나씩 처리한다 (동시 요청으로 상한 검사를 건너뛰지 못하게, Masker도 스레드 안전하지 않음).
    호출 한 번이 얼마나 쓸지는 미리 알 수 없으므로 실제 지출은 상한을 호출 1회분까지 넘을 수 있다.
    단가는 요청 모델과 실제 응답 모델 중 비싼 쪽. 보낸 뒤 실패한 호출(토큰 수 모름)과 SDK 자동 재시도는 합산하지 못한다."""
    from fastapi import FastAPI, HTTPException

    if not (0 < max_usd < math.inf) or max_calls < 1 or model not in prices:
        raise ValueError("상한·모델 설정 오류")
    app = FastAPI()
    state = {"calls": 0, "usd": 0.0}
    lock = threading.Lock()

    def cost(reply) -> float:
        served = getattr(reply, "served_model", None)
        cands = [prices[model]] + ([prices[served]] if served in prices else [])
        pin, pout = max(cands, key=lambda p: p[1])
        unknown = served not in (None, model) and served not in prices
        if unknown:   # 단가를 모르는 모델이 응답했으면 이후 호출을 막는다
            state["usd"] = max_usd
        return (reply.prompt_tokens * pin + reply.output_tokens * pout) / 1e6

    @app.post("/call")
    def call(body: dict):
        if not (isinstance(body.get("node"), str) and isinstance(body.get("messages"), list)
                and isinstance(body.get("schema"), dict)):
            raise HTTPException(400, "요청 형식 오류")
        with lock:
            if state["calls"] >= max_calls:
                raise HTTPException(429, "관문 호출 상한 도달")
            if state["usd"] >= max_usd:
                raise HTTPException(429, "관문 비용 상한 도달")
            state["calls"] += 1
            try:
                reply = llm(body["node"], body["messages"], body["schema"])
            except EgressBlocked as e:
                raise HTTPException(451, f"전송 거부: {e}") from e
            except Exception as e:  # noqa: BLE001 — 내용(요청 원문이 섞일 수 있음)은 응답에 싣지 않는다
                raise HTTPException(502, f"외부 호출 실패: {type(e).__name__}") from None
            state["usd"] += cost(reply)
            return asdict(reply)

    @app.get("/health")
    def health():
        return {"calls": state["calls"], "max_calls": max_calls, "usd": round(state["usd"], 4), "max_usd": max_usd}
    return app


def _prepare_socket(sock: Path) -> None:
    """소켓 디렉터리: 없으면 0700으로 만들고, 있으면 내 소유·0700인지 확인한다 (/tmp 같은 공용 디렉터리 거부)."""
    d = sock.parent
    if not d.exists():
        d.mkdir(mode=0o700, parents=True)
    st = d.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise SystemExit(f"소켓 디렉터리는 내 소유·권한 0700이어야 함: {d}")
    if sock.exists():
        sock.unlink()


def main(argv: list[str] | None = None) -> int:
    import uvicorn
    from dotenv import load_dotenv

    p = argparse.ArgumentParser()
    p.add_argument("--socket", required=True, help="Mac 쪽 Unix 소켓 경로 (권한 0700 디렉터리 안)")
    p.add_argument("--model", default=None)
    p.add_argument("--effort", default="medium")
    p.add_argument("--no-fallbacks", action="store_true", help="서버 측 대체 모델 끄기")
    p.add_argument("--max-calls", type=int, default=60)
    p.add_argument("--max-usd", type=_positive_usd, required=True, help="누적 비용 상한 (USD)")
    p.add_argument("--run", required=True, help="감사 기록 파일 이름 (data/egress/<run>.jsonl)")
    args = p.parse_args(argv)

    env = PROJECT_ROOT / ".env"
    load_dotenv(env)   # ANTHROPIC_API_KEY. 값은 출력하지 않는다
    server_mk = PROJECT_ROOT / ".server.mk"
    deny = deny_values_from(env, server_mk)
    from secure_fin_agent.egress.claude import DEFAULT_MODEL, PRICES
    model = args.model or DEFAULT_MODEL
    if model not in PRICES:
        p.error(f"단가를 모르는 모델이라 비용 상한을 계산할 수 없음: {model}")
    llm, _ = build_llm("external", allow_external=True, audit=jsonl_audit(AUDIT_DIR / f"{args.run}.jsonl"),
                       deny_values=deny, account_names=account_names_from(server_mk), model=model, effort=args.effort, fallbacks=not args.no_fallbacks)
    sock = Path(args.socket).expanduser()
    _prepare_socket(sock)
    os.umask(0o077)   # 소켓 파일도 0600으로 만든다
    print(f"관문 대기: {model}, 전송 금지 값 {len(deny)}개, 호출 상한 {args.max_calls}회, 비용 상한 ${args.max_usd}", flush=True)
    uvicorn.run(make_app(llm, args.max_calls, args.max_usd, model, PRICES), uds=str(sock), log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

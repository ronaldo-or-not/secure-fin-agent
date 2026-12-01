"""내부·외부 모드 선택.

- internal (기본): 사내 GPU 서버의 Ollama. 데이터가 사내망을 벗어나지 않으므로 마스킹을 하지 않는다.
  접근 통제·감사는 기존 운영 경로(승인 2단계·감사 봉인)가 맡는다.
- external: 상용 LLM API. 반드시 egress 관문(마스킹·비밀값 거부·감사 기록)을 거친다. 관문 없이 외부 클라이언트를
  돌려주지 않는다 (build_llm 기준. claude()를 직접 부르면 관문을 거치지 않으므로 운영 코드는 build_llm만 쓴다).
  기본값으로는 만들 수 없고 allow_external=True를 명시해야 한다.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from pathlib import Path

from secure_fin_agent.agent.llm import LLM, ollama
from secure_fin_agent.egress.masking import Masker

MODES = ("internal", "external")
MIN_DENY_LEN = 8   # 짧은 값(true·포트 번호 등)은 오탐이 많아 제외한다 (Masker와 같은 기준)


class ExternalNotAllowed(Exception):
    pass


SECRET_NAME_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|_OC|SERVER|HOST)$", re.IGNORECASE)
ASSIGN_RE = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[:?]?=\s*(.*?)\s*$")


def _assignments(*files: Path) -> list[tuple[str, str]]:
    out = []
    for f in files:
        if not f.exists():
            continue
        for line in f.read_text(encoding="utf-8").splitlines():
            m = ASSIGN_RE.match(line)
            if not m or line.lstrip().startswith("#"):
                continue
            value = re.split(r"\s+#", m.group(2), maxsplit=1)[0].strip().strip("'\"")   # 값 뒤 주석 제거
            if value:
                out.append((m.group(1), value))
    return out


def deny_values_from(*files: Path) -> list[str]:
    """전송 금지 값: 이름이 키·토큰·비밀번호·서버 주소인 항목의 값 (.env, .server.mk). `APP_ENV=production` 같은
    일반 설정값은 넣지 않는다 (그 단어가 들어간 모든 호출이 막힌다). 값은 메모리에만 두고 출력하지 않는다."""
    values: list[str] = []
    for name, v in _assignments(*files):
        if not SECRET_NAME_RE.search(name):
            continue
        values.append(v)
        host = v.rsplit("@", 1)[-1].split("://")[-1].split("/")[0].split(":")[0]   # user@host, URL → host
        if host != v:
            values.append(host)
    return [v for v in dict.fromkeys(values) if len(v) >= MIN_DENY_LEN]


def account_names_from(*files: Path) -> list[str]:
    """서버 계정 이름 (SERVER=user@host의 user). 테스트 출력의 홈 경로·pytest 임시 경로(pytest-of-<계정>)에 실린다."""
    names = []
    for name, v in _assignments(*files):
        if (name == "SERVER" or name.endswith("_SERVER")) and "@" in v:   # SSH 접속 대상만 (DB URL의 계정은 제외)
            names.append(v.split("://")[-1].split("@", 1)[0].split(":")[0])
    return [n for n in dict.fromkeys(names) if len(n) >= 4]


def build_llm(mode: str = "internal", *, host: str | None = None, allow_external: bool = False,
              audit: Callable[[dict], None] | None = None, deny_values: Iterable[str] = (),
              account_names: Iterable[str] = (),
              model: str | None = None, client=None, **claude_kwargs) -> tuple[LLM, Masker | None]:
    if mode not in MODES:
        raise ValueError(f"모드는 {MODES} 중 하나: {mode!r}")
    if mode == "internal":
        if not host:
            raise ValueError("내부 모드에는 Ollama 주소가 필요함")
        return ollama(host, model) if model else ollama(host), None
    if not allow_external:
        raise ExternalNotAllowed("외부 모드는 allow_external=True를 명시해야 함 (사내 데이터가 외부로 나감)")
    if audit is None:
        raise ExternalNotAllowed("외부 모드는 감사 기록 대상이 필요함")
    from secure_fin_agent.egress.claude import DEFAULT_MODEL, claude
    from secure_fin_agent.egress.gateway import egress_llm
    masker = Masker(deny_values, account_names=account_names)
    name = model or DEFAULT_MODEL
    return egress_llm(claude(name, client=client, **claude_kwargs), masker, audit, provider="anthropic", model=name), masker

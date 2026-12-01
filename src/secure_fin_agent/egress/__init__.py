"""외부 LLM API로 나가는 경로 (외부 모드). 내부 모드(사내 GPU의 Ollama)는 이 패키지를 쓰지 않는다.

- masking: 개인정보는 같은 형태의 대체값으로 바꾸고(가역), 비밀값·서버 주소는 전송을 거부한다
- gateway: LLM 호출을 감싸 마스킹 → 호출 → 복원하고, 원값 없이 감사 기록을 남긴다
- claude: Anthropic 공식 SDK로 Claude를 부르는 LLM 어댑터 (선택 의존성 `external`)
- profile: 내부·외부 모드 선택. 외부 모드는 명시적으로 허용해야만 만들 수 있다
"""

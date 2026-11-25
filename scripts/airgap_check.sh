#!/usr/bin/env bash
# 내부망 컨테이너에서 (1) 인터넷이 막혀 있고 (2) 내부 LLM 서버에는 닿는지 확인한다.
set -u
COMPOSE="docker compose -f docker/compose.yaml"
probe() { $COMPOSE exec -T app python -c "import urllib.request,sys; urllib.request.urlopen(sys.argv[1], timeout=5)" "$1" >/dev/null 2>&1; }
fail=0

echo "[1] 외부 인터넷 차단"
for url in https://www.google.com https://api.openai.com https://opendart.fss.or.kr; do
  if probe "$url"; then echo "  ✗ $url 접속됨 — 폐쇄망 아님"; fail=1
  else echo "  ✓ $url 차단"; fi
done

echo "[2] 내부 LLM 서버 접근"
if probe http://ollama:11434/api/tags; then echo "  ✓ ollama 접속 가능"
else echo "  ✗ ollama 접속 실패"; fail=1; fi

[ $fail -eq 0 ] && echo "폐쇄망 점검 통과" || echo "폐쇄망 점검 실패"
exit $fail

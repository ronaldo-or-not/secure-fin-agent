#!/usr/bin/env bash
# 파이프라인 비밀번호·키 생성 (서버에서 1회). 이미 있으면 덮어쓰지 않는다. 값은 화면에 출력하지 않는다.
set -euo pipefail
f="${1:-.env.pipeline}"
if [ -e "$f" ]; then echo "이미 있음: $f (덮어쓰지 않음)"; exit 0; fi
umask 077
{
  echo "MM_DB_PASSWORD=$(openssl rand -hex 24)"
  echo "N8N_ENCRYPTION_KEY=$(openssl rand -hex 32)"
  echo "REDIS_PASSWORD=$(openssl rand -hex 24)"
  echo "MM_ADMIN_PASSWORD=$(openssl rand -hex 16)Aa1!"
  echo "N8N_OWNER_PASSWORD=$(openssl rand -hex 16)Aa1"
} > "$f"
echo "생성: $f (권한 $(stat -c %a "$f" 2>/dev/null || stat -f %Lp "$f"))"

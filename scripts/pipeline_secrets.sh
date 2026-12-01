#!/usr/bin/env bash
# 파이프라인 비밀번호·키 생성 (서버에서). 이미 있는 값은 덮어쓰지 않고, 없는 키만 추가한다. 값은 화면에 출력하지 않는다.
# (Day 9 검토: openssl이 실패해도 echo는 성공해서 빈 값·약한 값으로 파일이 만들어질 수 있었다 → 값마다 길이 확인)
set -euo pipefail
f="${1:-.env.pipeline}"
umask 077
touch "$f"
chmod 600 "$f"
gen() {  # gen 이름 바이트수 [접미사]
  local name="$1" bytes="$2" suffix="${3:-}" value
  if grep -q "^${name}=" "$f"; then return 0; fi
  value="$(openssl rand -hex "$bytes")"
  if [ "${#value}" -ne $((bytes * 2)) ]; then echo "생성 실패: $name" >&2; exit 1; fi
  printf '%s=%s%s\n' "$name" "$value" "$suffix" >> "$f"
  echo "추가: $name"
}
gen MM_DB_PASSWORD 24
gen N8N_ENCRYPTION_KEY 32
gen REDIS_PASSWORD 24          # Day 19부터 운영자 계정(ops) 비밀번호
gen REDIS_API_PASSWORD 24      # Day 19: Redis ACL 계정별 비밀번호 (접수 API·실행기·배포 담당)
gen REDIS_RUNNER_PASSWORD 24
gen REDIS_DEPLOYER_PASSWORD 24
gen MM_ADMIN_PASSWORD 16 'Aa1!'
gen N8N_OWNER_PASSWORD 16 'Aa1'
gen API_TOKEN 32
gen ACTION_SECRET 32          # Day 12: 메신저 버튼 토큰 (실행기가 발급, 접수 API가 확인)
gen ALERT_WEBHOOK_TOKEN 32    # Day 12: n8n 알림 접수 웹훅 헤더 인증
gen RESULT_WEBHOOK_TOKEN 32   # Day 12: n8n 결과 알림 웹훅 헤더 인증 (실행기 → n8n)
gen DEPLOY_TOKEN 32           # Day 13: 반영 주체 (접수 API만 받음. n8n·실행기에는 주지 않음)
gen AUDIT_SECRET 32           # Day 13: 감사 로그 봉인 키 (접수 API·실행기. Redis에는 두지 않음)
gen MM_VERIFIER_PASSWORD 16 'Aa1!'   # Day 12: 시연용 검증자·승인자 계정
gen MM_APPROVER_PASSWORD 16 'Aa1!'
echo "완료: $f (권한 $(stat -c %a "$f" 2>/dev/null || stat -f %Lp "$f"))"

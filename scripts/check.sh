#!/usr/bin/env bash
# 커밋 전 점검. 하나라도 실패하면 0이 아닌 값으로 끝난다 → `make check && git commit ...` 으로 묶어서 쓴다.
# (예전에 점검 스크립트가 죽었는데 커밋이 그대로 진행된 적이 있어서 만듦)
set -euo pipefail
cd "$(dirname "$0")/.."

echo "[1/4] 비밀 파일이 스테이징되지 않았는지"
staged=$(git diff --cached --name-only --diff-filter=d)  # 삭제는 허용
if echo "$staged" | grep -E '(^|/)(\.env|\.server\.mk|.*\.key)$|\.DS_Store$'; then
  echo "중단: 커밋하면 안 되는 파일이 스테이징됨" >&2; exit 1
fi

echo "[2/4] 스테이징된 변경에 키처럼 보이는 값이 없는지"
# diff를 한 번만 뽑아 변수로 검사한다 (파이프로 넘기면 grep -q가 먼저 끝날 때 pipefail로 일치를 놓칠 수 있음)
staged_diff=$(git diff --cached -U0)
if [ -f .env ]; then
  # .env 값 자체를 출력하지 않고, 스테이징된 diff에 같은 값이 있는지만 확인한다
  while IFS='=' read -r name value; do
    [[ -z "${name// }" || "$name" == \#* || ${#value} -lt 8 ]] && continue
    if grep -qF -- "$value" <<< "$staged_diff"; then
      echo "중단: $name 의 값이 스테이징된 변경에 들어 있음" >&2; exit 1
    fi
  done < .env
fi
# 서버 주소·사용자 이름도 같은 방식으로 (Day 24: 옛 Makefile과 기록 파일에 들어가 이력을 다시 써야 했다)
if [ -f .server.mk ]; then
  sv=$(sed -nE 's/^SERVER[[:space:]]*[:?]?=[[:space:]]*//p' .server.mk | head -1 | tr -d '\r' | sed -E 's/[[:space:]]+$//')
  # 형식이 바뀌어 값을 못 읽으면 검사를 조용히 건너뛰지 않고 멈춘다 (Day 24 재검토)
  case "$sv" in ?*@?*) ;; *) echo "중단: .server.mk에서 SERVER(사용자@주소)를 읽지 못함" >&2; exit 1 ;; esac
  for value in "$sv" "${sv%@*}" "${sv#*@}"; do
    [ ${#value} -lt 4 ] && continue
    if grep -qF -- "$value" <<< "$staged_diff"; then
      echo "중단: 서버 주소 또는 사용자 이름이 스테이징된 변경에 들어 있음" >&2; exit 1
    fi
  done
fi

echo "[3/4] 린트"
uv run ruff check src tests services scripts

echo "[4/4] 테스트"
uv run pytest -q -p no:cacheprovider
echo "점검 통과"

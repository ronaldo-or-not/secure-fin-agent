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
if [ -f .env ]; then
  # .env 값 자체를 출력하지 않고, 스테이징된 diff에 같은 값이 있는지만 확인한다
  while IFS='=' read -r name value; do
    [[ -z "${name// }" || "$name" == \#* || ${#value} -lt 8 ]] && continue
    if git diff --cached -U0 | grep -qF -- "$value"; then
      echo "중단: $name 의 값이 스테이징된 변경에 들어 있음" >&2; exit 1
    fi
  done < .env
fi

echo "[3/4] 린트"
uv run ruff check src tests services scripts

echo "[4/4] 테스트"
uv run pytest -q -p no:cacheprovider
echo "점검 통과"

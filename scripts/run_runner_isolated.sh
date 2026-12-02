#!/usr/bin/env bash
# [서버] Day 19: 실행기를 bwrap 안에서 실행한다. 실행기 프로세스가 장악돼도 다음에 닿지 못하게 한다.
#   - docker 소켓(/run): docker 그룹 = 호스트 root
#   - 홈 전체(다른 프로젝트·~/.ssh·서명 키), 다른 사용자 홈(/home)
#   - .env.pipeline 전체 (실행기용 키 2개만 따로 만든 파일을 붙인다: Redis 실행기 계정, 감사 봉인 키.
#     버튼 토큰 서명 키·봇 토큰은 접수 API만 가진다 — Day 19 검토)
#   - 다른 프로세스 (PID 네임스페이스)
# 쓰기 가능: 작업 공간 기준 폴더(/tmp/sfa-ws-<uid>)와 임베딩 캐시만. 네트워크는 공유 (Redis 11530·Mattermost 11520·Ollama 11500).
# Agent 테스트는 bwrap 안에서 bwrap을 다시 만들 수 없어서(서버 AppArmor) 바깥의 테스트 실행 대리(sandbox_broker)에 맡긴다.
#
#   bash scripts/run_runner_isolated.sh [runner 인자...]     예: --name worker-1 --deployed <배포 저장소>
#   bash scripts/run_runner_isolated.sh --probe              같은 격리 안에서 탈출 시도 점검 (scripts/isolation_probe.py, 기록 남김)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
U="$(id -u)"
BASE="/tmp/sfa-ws-$U"            # 작업 공간 기준 (실행기 TMPDIR, 대리가 이 아래만 받음)
SOCKDIR="/tmp/sfa-broker-$U"     # 대리 소켓 (0700)
ENVDIR="/tmp/sfa-runner-env-$U"  # 실행기용 비밀값 파일 (0700/0600)
# Day 24 검토: 테스트 실행 대리의 bwrap은 홈을 가려 .env.pipeline을 숨긴다. 프로젝트가 홈 밖이면 대리를 거쳐 읽힌다 → 시작하지 않는다
# 실제 경로로 비교한다 (재검토: ~/proj가 홈 밖을 가리키는 링크면 논리 경로 비교는 통과하지만 대리 안에서는 실제 경로가 보인다)
case "$(cd "$ROOT" && pwd -P)/" in "$(cd "$HOME" && pwd -P)"/*) ;; *) echo "프로젝트가 홈 아래에 있어야 함 (대리 샌드박스가 홈을 가려 .env.pipeline을 숨긴다)" >&2; exit 1 ;; esac
mkdir -p -m 700 "$BASE" "$SOCKDIR" "$ENVDIR"
chmod 700 "$BASE" "$SOCKDIR" "$ENVDIR"
umask 077
ENVF="$ENVDIR/runner.env"
grep -E '^(REDIS_RUNNER_PASSWORD|AUDIT_SECRET)=' "$ROOT/.env.pipeline" > "$ENVF"
[ "$(grep -c . "$ENVF")" -eq 2 ] || { echo "실행기용 키 2개가 .env.pipeline에 없음" >&2; exit 1; }
mkdir -p "$ROOT/data/index/embeddings"

# 테스트 실행 대리: 환경 변수를 비우고 띄운다 (비밀값을 넘기지 않음).
# 옛 소켓을 먼저 지운다: 남아 있으면 새 대리가 뜨기 전에 '준비됨'으로 보고 접속해 거부됐다 (Day 19 서버 점검에서 재현)
rm -f "$SOCKDIR/broker.sock"
(cd "$ROOT" && exec env -i PATH=/usr/bin:/bin HOME="$HOME" LANG=C.UTF-8 PYTHONPATH="$ROOT/src" \
  "$PY" -m secure_fin_agent.mcp_server.sandbox_broker --socket "$SOCKDIR/broker.sock" --base "$BASE") &
BROKER=$!
# || true: 대리가 먼저 끝나 있으면 kill이 실패하고 set -e 아래에서 트랩이 중간에 끝나 키 파일이 남는다 (Day 24 배포 담당 래퍼에서 발견)
trap 'kill "$BROKER" 2>/dev/null || true; rm -f "$ENVF" "$SOCKDIR/broker.sock"' EXIT
for _ in $(seq 300); do [ -S "$SOCKDIR/broker.sock" ] && break; kill -0 "$BROKER" 2>/dev/null || break; sleep 0.1; done
[ -S "$SOCKDIR/broker.sock" ] && kill -0 "$BROKER" 2>/dev/null || { echo "테스트 실행 대리가 뜨지 않음" >&2; exit 1; }

BASEPY="$("$PY" -c 'import sys; print(sys.base_prefix)')"
BASEPY="$(dirname "$BASEPY")"   # uv python 폴더 전체: .venv/bin/python이 중간 링크 폴더(cpython-3.12-…)를 거쳐 실제 폴더로 이어진다
binds=(--ro-bind "$ROOT" "$ROOT" --ro-bind /dev/null "$ROOT/.env.pipeline"
       --bind "$ROOT/data/index/embeddings" "$ROOT/data/index/embeddings"
       --ro-bind "$BASEPY" "$BASEPY")
# 모델 파일(hub)만 붙인다. ~/.cache/huggingface/token 같은 인증 파일은 보이지 않게 (Day 19 검토)
[ -d "$HOME/.cache/huggingface/hub" ] && binds+=(--ro-bind "$HOME/.cache/huggingface/hub" "$HOME/.cache/huggingface/hub")
# --deployed 경로가 프로젝트 밖이면 읽기 전용으로 붙인다
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  if [ "${args[$i]}" = "--deployed" ]; then
    d="$(cd "${args[$((i + 1))]}" && pwd)"
    case "$d" in "$ROOT"/*) ;; *) binds+=(--ro-bind "$d" "$d") ;; esac
  fi
done

if [ "${1:-}" = "--probe" ]; then
  shift
  CMD=("$PY" "$ROOT/scripts/isolation_probe.py" "$ENVF" "$SOCKDIR/broker.sock" "$BASE")
  PROBE_IPS="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' sfa-pipeline-api-1 2>/dev/null || true)"
else
  CMD=("$PY" -m secure_fin_agent.orchestrator.runner "$@")
fi

home_hide=()
case "$HOME" in /home/*) home_hide=(--tmpfs /home) ;; esac
bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /run --tmpfs /tmp "${home_hide[@]}" --tmpfs "$HOME" \
  "${binds[@]}" --bind "$BASE" "$BASE" --bind "$SOCKDIR" "$SOCKDIR" --ro-bind "$ENVF" "$ENVF" \
  --unshare-pid --die-with-parent --new-session --chdir "$ROOT" \
  --clearenv --setenv PATH /usr/bin:/bin --setenv HOME "$HOME" --setenv LANG C.UTF-8 --setenv TMPDIR "$BASE" \
  --setenv PYTHONPATH "$ROOT/src" --setenv SFA_ENV_FILE "$ENVF" --setenv SFA_SANDBOX_BROKER "$SOCKDIR/broker.sock" \
  --setenv HF_HUB_OFFLINE 1 --setenv SFA_PROBE_API_IPS "${PROBE_IPS:-}" \
  "${CMD[@]}"

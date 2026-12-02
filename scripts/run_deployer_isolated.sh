#!/usr/bin/env bash
# [서버] Day 24: 배포 담당을 bwrap 안에서 실행한다 (Day 19 실행기 격리와 같은 방식).
# Day 14~23의 배포 담당은 반영 요청을 접수 API 컨테이너 안에서 보내려고 docker exec를 썼다 → docker 그룹(= 호스트 root)이 필요했다.
# 지금 배포 담당은 docker를 쓰지 않는다 (배포 토큰 하나로 접수 API 컨테이너 IP에 직접 요청). 이 래퍼는 배포 담당이 장악돼도 다음에 닿지 못하게 한다.
#   - docker 소켓(/run), 홈 전체(~/.ssh·서명 키·다른 프로젝트), 다른 사용자 홈(/home), 다른 프로세스(PID 네임스페이스)
#   - .env.pipeline 전체 (배포 담당용 키 3개만 따로 만든 파일을 붙인다: Redis 배포 담당 계정(읽기만), 배포 토큰,
#     fin-service 알림 웹훅 토큰. API 토큰·감사 봉인 키·버튼 서명 키·봇 토큰·운영자 Redis 비밀번호는 없다)
# 쓰기 가능: 배포 저장소(--deployed), 기록 폴더(--record의 폴더), 스테이징 기준 폴더. 프로젝트는 읽기 전용. 네트워크는 공유.
# 남는 권한(배포 담당의 일 자체): 배포 저장소를 바꾸고 fin-service를 다시 띄울 수 있다. 배포 토큰으로 반영 요청을 보낼 수 있지만
#   접수 API는 승인 상태이고 감사 검사(영수증·검증자 ≠ 승인자)를 통과한 장애만 반영으로 바꾼다.
# 스테이징 테스트는 bwrap 안에서 bwrap을 다시 만들 수 없어서(서버 AppArmor) 바깥의 테스트 실행 대리(sandbox_broker)에 맡긴다.
# 실행기와 같은 서버에서 함께 돌므로 기준 폴더·소켓·키 파일은 실행기와 다른 경로를 쓴다 (실행기 래퍼가 끝날 때 자기 소켓을 지운다).
#
#   bash scripts/run_deployer_isolated.sh --deployed <배포 저장소> --record <기록 파일> [--port 11550] [--once]
#   bash scripts/run_deployer_isolated.sh --probe --deployed <배포 저장소> --record <기록 파일>   같은 격리 안에서 점검 (기록 남김)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
U="$(id -u)"
BASE="/tmp/sfa-deploy-ws-$U"          # 스테이징 기준 (TMPDIR, 대리가 이 아래만 받음)
SOCKDIR="/tmp/sfa-deploy-broker-$U"   # 대리 소켓 (0700)
ENVDIR="/tmp/sfa-deploy-env-$U"       # 배포 담당용 비밀값 파일 (0700/0600)
mkdir -p -m 700 "$BASE" "$SOCKDIR" "$ENVDIR"
chmod 700 "$BASE" "$SOCKDIR" "$ENVDIR"
umask 077
ENVF="$ENVDIR/deployer.env"
BROKER="" CHILD=""
# 트랩을 키 파일을 만들기 전에 건다 (Day 24 검토: docker inspect 실패 등으로 중간에 끝나면 키 파일이 남았다).
# 각 명령 뒤 || true: set -e 아래에서 이미 끝난 프로세스를 kill하면 실패로 트랩이 중간에 끝나 대리가 남았다 (Day 24 서버 첫 실행)
cleanup() { if [ -n "$CHILD" ]; then kill "$CHILD" 2>/dev/null || true; fi
            if [ -n "$BROKER" ]; then kill "$BROKER" 2>/dev/null || true; fi
            rm -f "$ENVF" "$SOCKDIR/broker.sock"; }
trap cleanup EXIT
trap 'exit 143' TERM INT

# 테스트 실행 대리의 bwrap은 홈 전체를 가리고 필요한 경로만 다시 붙인다. 프로젝트가 홈 밖에 있으면 대리 안에서 .env.pipeline이 보인다
# (Day 24 검토: 배포 담당이 기준 폴더에 테스트를 두고 대리에 맡기면 읽을 수 있음) → 홈 아래가 아니면 시작하지 않는다
# 실제 경로로 비교한다 (재검토: ~/proj가 홈 밖을 가리키는 링크면 논리 경로 비교는 통과하지만 대리 안에서는 실제 경로가 보인다)
case "$(cd "$ROOT" && pwd -P)/" in "$(cd "$HOME" && pwd -P)"/*) ;; *) echo "프로젝트가 홈 아래에 있어야 함 (대리 샌드박스가 홈을 가려 .env.pipeline을 숨긴다)" >&2; exit 1 ;; esac

probe=0
if [ "${1:-}" = "--probe" ]; then probe=1; shift; fi
args=("$@")
deployed="" record=""
for ((i = 0; i < ${#args[@]}; i++)); do
  case "${args[$i]}" in
    --deployed) deployed="${args[$((i + 1))]:-}" ;;
    --record) record="${args[$((i + 1))]:-}" ;;
    --api-url) echo "--api-url은 래퍼가 정한다 (넘기지 않음)" >&2; exit 1 ;;
  esac
done
[ -n "$deployed" ] && [ -d "$deployed" ] || { echo "--deployed <배포 저장소> 필요" >&2; exit 1; }
[ -n "$record" ] || { echo "--record <기록 파일> 필요" >&2; exit 1; }
deployed="$(cd "$deployed" && pwd -P)"
mkdir -p "$(dirname "$record")"
recdir="$(cd "$(dirname "$record")" && pwd -P)"
# 쓰기 가능으로 붙일 폴더 확인 (Day 24 검토: --record ~/x.jsonl이면 가린 홈 전체가 쓰기 가능으로 다시 붙었다).
# /·홈·프로젝트와 그 상위, 프로젝트의 data/ 밖, 홈의 ~/.ssh·~/.config·~/.local·~/.cache·~/.gnupg 아래는 거부한다
writable_ok() {
  local d="$1" real_home real_root
  real_home="$(cd "$HOME" && pwd -P)"; real_root="$(cd "$ROOT" && pwd -P)"
  [ "$d" != "/" ] || return 1
  case "$real_home/" in "$d"/*) return 1 ;; esac
  case "$real_root/" in "$d"/*) return 1 ;; esac
  # 프로젝트 아래는 data/만 (재검토: --deployed $ROOT/src면 대리·래퍼가 바깥에서 실행하는 코드를 배포 담당이 고칠 수 있다)
  case "$d/" in "$real_root"/*) case "$d/" in "$real_root/data"/*) ;; *) return 1 ;; esac ;; esac
  for h in .ssh .config .local .cache .gnupg; do case "$d/" in "$real_home/$h"/*) return 1 ;; esac; done
  return 0
}
writable_ok "$deployed" || { echo "--deployed 폴더를 쓰기 가능으로 붙일 수 없음 (홈·프로젝트·/ 또는 그 상위, 홈의 설정 폴더)" >&2; exit 1; }
writable_ok "$recdir" || { echo "--record 폴더를 쓰기 가능으로 붙일 수 없음 (홈·프로젝트·/ 또는 그 상위, 홈의 설정 폴더)" >&2; exit 1; }

grep -E '^(REDIS_DEPLOYER_PASSWORD|DEPLOY_TOKEN|ALERT_WEBHOOK_TOKEN)=' "$ROOT/.env.pipeline" > "$ENVF"
[ "$(grep -c . "$ENVF")" -eq 3 ] || { echo "배포 담당용 키 3개가 .env.pipeline에 없음" >&2; exit 1; }

# 접수 API 주소는 이 래퍼(운영자 쪽)가 docker로 조회해 넘긴다. 배포 담당 안에서는 docker 소켓이 보이지 않는다
ips="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' sfa-pipeline-api-1)"
read -r -a iparr <<< "$ips"
[ "${#iparr[@]}" -eq 1 ] || { echo "접수 API 컨테이너 IP가 하나가 아님 (${#iparr[@]}개)" >&2; exit 1; }
API_URL="http://${iparr[0]}:8000"

# 테스트 실행 대리: 환경 변수를 비우고 띄운다 (비밀값을 넘기지 않음). 옛 소켓을 먼저 지운다 (Day 19 경합)
rm -f "$SOCKDIR/broker.sock"
(cd "$ROOT" && exec env -i PATH=/usr/bin:/bin HOME="$HOME" LANG=C.UTF-8 PYTHONPATH="$ROOT/src" \
  "$PY" -m secure_fin_agent.mcp_server.sandbox_broker --socket "$SOCKDIR/broker.sock" --base "$BASE") &
BROKER=$!
for _ in $(seq 300); do [ -S "$SOCKDIR/broker.sock" ] && break; kill -0 "$BROKER" 2>/dev/null || break; sleep 0.1; done
[ -S "$SOCKDIR/broker.sock" ] && kill -0 "$BROKER" 2>/dev/null || { echo "테스트 실행 대리가 뜨지 않음" >&2; exit 1; }

BASEPY="$("$PY" -c 'import sys; print(sys.base_prefix)')"
BASEPY="$(dirname "$BASEPY")"   # uv python 폴더 전체 (Day 19와 같은 이유)
binds=(--ro-bind "$ROOT" "$ROOT" --ro-bind /dev/null "$ROOT/.env.pipeline" --ro-bind "$BASEPY" "$BASEPY"
       --bind "$deployed" "$deployed" --bind "$recdir" "$recdir")

if [ "$probe" = 1 ]; then
  CMD=("$PY" "$ROOT/scripts/deployer_isolation_probe.py" "$ENVF" "$SOCKDIR/broker.sock" "$BASE" "$deployed" "$recdir" "$API_URL")
else
  CMD=("$PY" -m secure_fin_agent.e2e.deployer "$@" --api-url "$API_URL")
fi

home_hide=()
case "$HOME" in /home/*) home_hide=(--tmpfs /home) ;; esac
# 백그라운드로 띄우고 기다린다: 시연 스크립트가 래퍼에 SIGTERM을 보내면 (위 TERM 트랩 → EXIT 트랩) bwrap을 끝내고(--die-with-parent, PID 네임스페이스라
# 안의 fin-service까지 끝남) EXIT 트랩이 대리·키 파일을 지운다
bwrap --ro-bind / / --dev /dev --proc /proc --tmpfs /run --tmpfs /tmp "${home_hide[@]}" --tmpfs "$HOME" \
  "${binds[@]}" --bind "$BASE" "$BASE" --bind "$SOCKDIR" "$SOCKDIR" --ro-bind "$ENVF" "$ENVF" \
  --unshare-pid --die-with-parent --new-session --chdir "$ROOT" \
  --clearenv --setenv PATH /usr/bin:/bin --setenv HOME "$HOME" --setenv LANG C.UTF-8 --setenv TMPDIR "$BASE" \
  --setenv PYTHONPATH "$ROOT/src" --setenv SFA_ENV_FILE "$ENVF" --setenv SFA_SANDBOX_BROKER "$SOCKDIR/broker.sock" \
  "${CMD[@]}" &
CHILD=$!
wait "$CHILD"

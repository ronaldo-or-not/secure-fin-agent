# 시연 실행 절차서 (Day 21)

끝까지 시연(운영 장애 → 알림 → Agent → 2단계 승인 → 반영 → 감사 로그)을 촬영하기 위한 절차다. 촬영은 사용자가 한다.
모든 명령은 서버에서, 저장소 루트(`~/secure-fin-agent`)에서 실행한다. 비밀값은 `.env.pipeline`에만 있고 명령줄·화면에 내지 않는다.

## 0. 촬영 전 확인 (화면에 내지 않음)

| 확인 | 명령 | 기대 |
|---|---|---|
| 커밋된 코드인지 | `git status --short --untracked-files=no` | 출력 없음 |
| 파이프라인 | `make pipeline-up && make pipeline-ps` | api·mattermost·n8n·postgres·proxy·redis 모두 Up (`--build`로 접수 API 이미지를 다시 만든다) |
| 설정 | `.venv/bin/python scripts/pipeline_setup.py` | 역할 등록·n8n 흐름 정리 (처음 한 번 서명 키 교체가 나오면 `docker compose ... up -d api`로 접수 API를 다시 띄운다) |
| Redis 계정 분리 | `.venv/bin/python scripts/acl_check.py` | `all_pass True` |
| 실행기 격리 | `.venv/bin/python scripts/runner_isolation_check.py` | `all_pass True` (13가지) |
| 배포 담당 격리 (Day 24) | `.venv/bin/python scripts/deployer_isolation_check.py --deployed ~/sfa-e2e-deployed` (1의 setup 뒤) | `all_pass True` (20가지) |
| Agent 샌드박스 | `.venv/bin/python scripts/sandbox_escape_check.py` | `all_pass True` (9가지) |
| GPU·Ollama | `curl -s 127.0.0.1:11500/api/version` | 버전 응답 (11434는 다른 사용자의 것이므로 쓰지 않는다) |
| 남은 프로세스·포트 | `ps -u $USER -o pid,args \| grep -E "runner\|deployer\|sandbox_broker" \| grep -v grep`, `ss -ltn \| grep 11550` | 둘 다 출력 없음 |

Mac에서 화면을 보려면 `make pipeline-tunnel` (n8n 11510·Mattermost 11520). 촬영이 끝나면 터널을 닫는다.

## 1. 시연 (Day 19 기록: 장애 요청부터 반영까지 122.4초)

```bash
rm -rf ~/sfa-e2e-deployed
.venv/bin/python scripts/e2e_demo.py setup --deployed ~/sfa-e2e-deployed
.venv/bin/python scripts/e2e_demo.py run --deployed ~/sfa-e2e-deployed --attempts 3 --isolated --day demo
```

화면에 보여 줄 순서와 근거 (Day 19 기록 `data/pipeline/day19-e2e-20261201-191439.json`에서 걸린 시간):

| 단계 | 보이는 것 | 설명할 점 |
|---|---|---|
| 1. 운영 장애 | fin-service 원천징수 요청이 500 | 지방소득세 비율 상수를 float으로 넣은 장애 (DEMO, 평가 시나리오와 겹치지 않음) |
| 2. 알림 → 접수 | n8n 실행 목록에 알림 접수 1건 | n8n은 알림 정리만 한다. 버튼·승인 경로에는 없다 (Day 19) |
| 3. Agent | 실행기 로그 (`data/pipeline/runner.log`) | 실행기는 bwrap 안에서 돈다 (docker 소켓·홈·비밀값 파일이 보이지 않음). Agent가 쓴 테스트는 또 다른 bwrap에서 |
| 4. 승인 요청 | Mattermost `incidents` 채널에 메시지 + [검증 완료]·[반려] | 게시는 접수 API가 한다. 버튼 토큰은 장애·단계·결과 diff에 묶여 있다 |
| 5. 검증 | verifier1이 [검증 완료] → 같은 메시지가 [승인]·[반려]로 바뀜 | 검증자 역할만 검증할 수 있다. 콜백은 Mattermost에서 접수 API로 바로 간다 |
| 6. 승인 | approver1이 [승인] | 검증한 사람은 승인할 수 없다 (사용자 id로 판정) |
| 7. 반영 | 배포 담당이 스테이징(bwrap)에서 diff를 다시 확인한 뒤 적용, 같은 요청이 200 | 반영은 배포 토큰을 가진 별도 주체만. 감사 로그가 영수증과 앵커까지 확인. 배포 담당도 bwrap 안에서 돌고 docker를 쓰지 않는다 (Day 24) |
| 8. 감사 | `GET /incidents/<id>/audit` → 7/7 봉인 | 이력을 고치거나 Redis에서 상태만 바꾸면 반영이 거부된다 (Day 13 시연) |

클릭은 시연 스크립트가 고정 규칙으로 누른다 (`clicks_by`: 사람 판단 아님). 촬영에서 사람이 누르려면 스크립트 대신 Mattermost 화면에서
verifier1·approver1로 로그인해 누른다 (비밀번호는 `.env.pipeline`의 `MM_VERIFIER_PASSWORD`·`MM_APPROVER_PASSWORD`, 화면에 내지 않음).

## 2. 시연에서 말하지 않을 것 (근거가 없는 주장)

- "Agent가 장애를 고친다": 이 장애는 스택 트레이스가 원인 위치를 직접 보여 주는 쉬운 장애다. Agent 능력의 근거는 평가 문서 (`docs/agent-eval-v3.md`)
- "보안이 완전하다": 남은 한계는 `docs/week3.md` Day 19·24 (배포 담당은 배포 저장소·배포 토큰을 가진다, 실행기는 감사 봉인 키 보유, Redis 메모리 채우기)

## 3. 촬영 후

1. `ps`·`ss`로 남은 프로세스·포트 확인 (시연 스크립트가 끝낼 때 실행기·배포 담당·대리를 내린다)
2. 기록 `data/pipeline/demo-e2e-*.json`을 Mac으로 가져오기 (`make fetch-results`, Mac에서)
3. SSH 터널 닫기

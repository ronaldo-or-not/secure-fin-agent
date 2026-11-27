# 007. 실행 환경: GPU 서버 한 대 + Docker Compose
상태: 채택 (2026-11-26, Day 8)

## 맥락
2주차 파이프라인에는 n8n, 사내 메신저(Mattermost + PostgreSQL), 큐(Redis), 접수 API(FastAPI), Agent 워커, LLM(Ollama)이 필요하다.
- Mac: 디스크 여유 4.4GB, Docker 메모리 8GB → 모두 올리기 어렵다
- GPU 서버: 처음에는 Docker를 쓸 수 없었다 (관리자 권한 없음, Ubuntu 26.04가 AppArmor로 비특권 사용자 네임스페이스를 제한해서
  root 없는 Docker·Podman도 불가). 사용자가 Docker 공식 저장소로 설치했다 (엔진 29.10.1, Compose v5.8.0)

## 결정
GPU 서버 한 대에서 모두 돌린다. n8n·Mattermost·PostgreSQL·Redis는 Docker Compose(`docker/compose.pipeline.yaml`), Ollama와 Agent 워커는 서버에서 직접.
"폐쇄망 서버 한 대에서 다 돈다"는 프로젝트의 주장과 가장 가깝다.

## 공용 서버 수칙 (테스트로 고정: `tests/test_pipeline_config.py`)
- 포트는 서버 localhost(127.0.0.1)에만 연다. Mac에서는 SSH 터널(`make pipeline-tunnel`)로 접속
- 다른 사용자와 겹치지 않는 115xx 포트: n8n 11510, Mattermost 11520, Redis 11530 (Ollama 11500 옆)
- 서버 폴더를 컨테이너에 연결하지 않는다 (이름 있는 볼륨만). docker 그룹은 사실상 root 권한이기 때문
- 이미지 버전 고정 (latest 금지, 2026-11-26 기준 2주 이상 지난 버전): n8n 2.46.7, Mattermost 11.11.4, PostgreSQL 17.12, Redis 8.2.11
- 비밀번호·키·봇 토큰은 `.env.pipeline` (git 제외, 권한 600, 화면에 출력하지 않음). `make sync-server`의 rsync `--delete`가
  서버에만 있는 이 파일을 지우지 않게 제외 목록에 넣었다 (처음 설계에서 빠져 있었고, 지워졌다면 DB 비밀번호를 잃었을 것)
- n8n·Mattermost의 사용 통계 전송·업데이트 확인을 끈다

## n8n → 메신저 연결 방식
웹훅 URL이 아니라 **봇 계정 토큰**으로 보낸다. 웹훅 URL은 그 자체가 비밀이라 흐름 파일(git)에 넣으면 새어 나간다.
토큰은 n8n 자격 증명(N8N_ENCRYPTION_KEY로 암호화)에 넣고, 흐름 파일에는 자격 증명 이름만 남긴다. Day 12의 승인 버튼도 이 방식이 필요하다.

## 확인 (Day 8)
- n8n 웹훅 → 봇 토큰으로 Mattermost `incidents` 채널에 메시지 게시 성공
- 메모리: n8n 약 750MB, Mattermost 약 210MB, PostgreSQL 약 50MB, Redis 약 5MB (서버 여유 45GB)

## 네트워크: 외부 차단 (Day 9)
- Day 8 구성은 일반 브리지 네트워크라 **n8n 컨테이너가 외부 인터넷에 접속됐다** (huggingface.co:443 성공). 폐쇄망이 아니었다.
- Day 9: 모든 서비스(n8n·Mattermost·PostgreSQL·Redis·접수 API)는 외부로 나가는 경로가 없는 내부 네트워크(`internal: true`)에만 둔다.
  바깥(서버 localhost)에서 들어오는 연결은 nginx 프록시 하나가 TCP로 전달한다 (n8n 11510, Mattermost 11520, Redis 11530, 접수 API 11540).
  프록시 설정은 서버 폴더를 연결하지 않고 compose 파일 안(`configs`)에 둔다.
- 확인 (대조군 포함):
  - 대조군: edge 네트워크의 프록시 → huggingface.co **접속됨** (서버 자체는 인터넷이 된다)
  - n8n → huggingface.co 도메인 조회 실패, 1.1.1.1:443 직접 접속 네트워크 도달 불가 / 접수 API → 둘 다 실패
  - 내부끼리(n8n → 접수 API, n8n → Mattermost)는 정상
- 남은 한계: 프록시 컨테이너는 외부 접속이 된다 (들어오는 연결 전달용이라 edge에 붙어야 함). 서버에서 직접 도는 Ollama·Agent 워커는
  서버의 네트워크를 그대로 쓴다 (워커의 외부 차단은 테스트 실행 샌드박스(bwrap)가 맡는다)

## 공용 서버에서 127.0.0.1의 의미 (Day 9 검토 후)
- 127.0.0.1 바인딩은 **외부 네트워크**만 막는다. 같은 서버의 다른 사용자는 그 포트에 접근할 수 있다
- 그래서 호스트에 여는 포트는 최소로 (n8n·Mattermost 화면, Redis는 서버 워커용) 하고, 모두 인증을 둔다. 접수 API는 호스트 포트를 열지 않는다
- 명령줄 인자는 `ps`로 모든 사용자에게 보인다 → 비밀값은 환경 변수나 설정 파일로만 (테스트로 고정)

## 한계
- 설치 파일(이미지·패키지)을 서버가 인터넷에서 직접 받았다. 실제 폐쇄망에서는 수집망에서 받아 반입해야 한다 (단순화)
- 서버 한 대라 장애 격리·이중화는 다루지 않는다

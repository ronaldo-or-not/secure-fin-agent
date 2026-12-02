COMPOSE := docker compose -f docker/compose.yaml
TODAY := $(shell date +%Y%m%d)

.PHONY: setup setup-external hooks test lint check airgap-up airgap-down airgap-check bundle-key export import check-server sync-server transfer

setup: hooks      ## 개발 환경 구성 (폐쇄망: 외부 API SDK 제외)
	uv sync --extra agent

setup-external: hooks   ## [Mac] 외부 모드 관문용: 외부 API SDK 포함
	uv sync --all-extras

hooks:            ## 커밋 관문 설치: 모든 커밋 전에 scripts/check.sh 실행 (.githooks/pre-commit)
	git config core.hooksPath .githooks

test:             ## 단위 테스트
	uv run pytest -q

lint:
	uv run ruff check src tests services scripts

check:            ## 커밋 전 점검 (비밀 파일·키 값, 린트, 테스트). 사용: make check && git commit ...
	bash scripts/check.sh

airgap-up:        ## [내부망] 외부 통신이 차단된 네트워크로 실행
	$(COMPOSE) up -d --build

airgap-down:
	$(COMPOSE) down

airgap-check:     ## 외부 차단 + 내부 LLM 접근 확인
	bash scripts/airgap_check.sh

bundle-key:       ## [수집망] 번들 서명 키 생성 (~/.config/secure-fin-agent/bundle.key, 권한 600, 덮어쓰지 않음)
	uv run python -m secure_fin_agent.collect.bundle keygen

export:           ## [수집망] data/raw → 반출 번들 + .sha256 + .sig (서명 키 필요)
	uv run python -m secure_fin_agent.collect.bundle export data/raw data/outbox/bundle-$(TODAY).tar.gz

import:           ## [내부망] 서명·해시·경로 검증 후 반입. 예: make import BUNDLE=data/outbox/bundle-20261125.tar.gz
	uv run python -m secure_fin_agent.collect.bundle import $(BUNDLE) data/inbox

# Day 2 collect, Day 5 index, Day 6 mcp, Day 7 eval 타깃은 구현하면서 추가

# GPU 서버로 코드 동기화. API 키(.env)와 원본 데이터는 절대 보내지 않는다.
# 키는 수집망(Mac)에만 두고, 서버(내부망 역할)는 반입된 번들만 받는다.
# 서버 주소는 저장소에 넣지 않는다. .server.mk(git 제외)에 SERVER := user@host, SERVER_PORT := 22 형태로 둔다.
-include .server.mk
check-server:
	@test -n "$(SERVER)" || { echo "SERVER 미설정: .server.mk 에 SERVER, SERVER_PORT 를 적어 두세요"; exit 1; }

sync-server: check-server
	rsync -az --delete -e "ssh -p $(SERVER_PORT)" \
	  --exclude /mutants --exclude .env --exclude .env.pipeline --exclude .server.mk --exclude .venv --exclude __pycache__ --exclude .pytest_cache \
	  --exclude 'data/raw/*' --exclude 'data/outbox/*' --exclude 'data/inbox/*' --exclude 'data/index/embeddings' \
	  --exclude 'data/processed/*' --exclude 'data/index/*' --exclude 'data/transfer/*' --exclude 'models/*' \
	  --filter 'protect data/eval/**' --filter 'protect data/pipeline/**' \
	  ./ $(SERVER):~/secure-fin-agent/
# protect: 서버에서 만든 측정 결과는 Mac에 없어도 지우지 않는다 (Day 10: --delete가 첫 PILOT 실행 기록을 지움,
# Day 12: 같은 일이 data/pipeline 시연 기록에 반복됨 → tests/test_pipeline_config.py가 서버 결과 폴더마다 보호를 확인)

fetch-results: check-server  ## [Mac] 서버의 측정 결과(data/eval)를 가져온다 (지우지 않음)
	rsync -az -e "ssh -p $(SERVER_PORT)" $(SERVER):~/secure-fin-agent/data/eval/ ./data/eval/
	rsync -az -e "ssh -p $(SERVER_PORT)" $(SERVER):~/secure-fin-agent/data/pipeline/ ./data/pipeline/

fin-run:          ## 장애 대상 서비스 실행 (http://localhost:8100/docs)
	uv run uvicorn fin_service.main:app --app-dir services/fin_service --port 8100

incident:         ## 장애 주입. 예: make incident N=03
	uv run python -m secure_fin_agent.eval.incidents inject $(N)

incident-reset:   ## 주입한 장애 복구
	uv run python -m secure_fin_agent.eval.incidents reset

incident-list:
	uv run python -m secure_fin_agent.eval.incidents list

incident-verify:  ## 모든 시나리오가 테스트에 잡히는지 검증 (서비스 복사본에서 실행, 결과: eval/incidents/expected_failures.json)
	uv run python -m secure_fin_agent.eval.incidents verify

incident-prepare: ## Agent 평가용 작업 공간. 예: make incident-prepare N=03 WS=/tmp/ws03
	uv run python -m secure_fin_agent.eval.incidents prepare $(N) $(WS)

incident-grade:   ## 작업 공간 채점 (숨긴 테스트 포함). 예: make incident-grade N=03 WS=/tmp/ws03
	uv run python -m secure_fin_agent.eval.incidents grade $(N) $(WS)

mutation:         ## fin-service 뮤테이션 테스트 (결과: make mutation-results)
	cd services/fin_service && ../../.venv/bin/mutmut run

mutation-results:
	cd services/fin_service && ../../.venv/bin/mutmut results

mutation-guards:   ## 방어 코드(작업 공간·Agent 그래프·장애 큐·채점기) 뮤테이션 테스트 → eval/mutation/guards.json, 보고서 표
	rm -rf mutants && uv run mutmut run --max-children 4
	uv run python -m secure_fin_agent.eval.mutation_guards collect --fresh
	uv run python -m secure_fin_agent.eval.mutation_guards report

mutation-rerun:   ## [서버] 생존 변형 일부만 다시 돌림 (LIST=이름 목록 파일). 빈 목록이면 mutmut이 전체를 돌리므로 거부 (Day 23)
	@test -s "$(LIST)" || { echo "LIST 파일이 없거나 비어 있음: 빈 목록으로 mutmut run을 부르면 변형 전체(수 시간)를 돌린다"; exit 1; }
	@n=$$(cat "$(LIST)" | wc -w); test $$n -gt 0 || { echo "LIST에 변형 이름이 없음"; exit 1; }; echo "변형 $$n개 다시 돌림"
	nice -n 19 .venv/bin/mutmut run --max-children 4 $$(cat "$(LIST)")

collect:          ## [수집망] 법령·FRED 수집 → data/raw/
	uv run python -m secure_fin_agent.collect all

bundle-key-push: check-server  ## 서명 키를 서버에 1회 배포 (실제 망연계에서는 번들과 다른 경로로 사전 배포)
	ssh -p $(SERVER_PORT) $(SERVER) 'mkdir -p -m 700 ~/.config/secure-fin-agent' && \
	scp -q -P $(SERVER_PORT) ~/.config/secure-fin-agent/bundle.key $(SERVER):.config/secure-fin-agent/bundle.key && \
	ssh -p $(SERVER_PORT) $(SERVER) 'chmod 600 ~/.config/secure-fin-agent/bundle.key'

transfer: check-server  ## [수집망→내부망] 최신 반출 번들을 서버로 보내고 서버에서 검증·반입
	@B=$$(ls -t data/outbox/bundle-*.tar.gz | head -1); \
	ssh -p $(SERVER_PORT) $(SERVER) 'mkdir -p ~/secure-fin-agent/data/transfer' && \
	scp -q -P $(SERVER_PORT) $$B $$B.sha256 $$B.sig $(SERVER):~/secure-fin-agent/data/transfer/ && \
	ssh -p $(SERVER_PORT) $(SERVER) "cd ~/secure-fin-agent && ~/.local/bin/uv run python -m secure_fin_agent.collect.bundle import data/transfer/$$(basename $$B) data/inbox"

knowledge-docs:   ## 지식베이스 마크다운 일부를 DOCX·PDF·XLSX·PPTX·PNG로 변환
	uv run python scripts/build_knowledge_docs.py

# ── 2주차 파이프라인 (GPU 서버에서 실행) ─────────────────────────
PIPELINE := docker compose -f docker/compose.pipeline.yaml --env-file .env.pipeline

pipeline-secrets: ## [서버] 비밀번호·키 생성 (.env.pipeline, 권한 600, 덮어쓰지 않음)
	bash scripts/pipeline_secrets.sh

pipeline-up:      ## [서버] n8n·Mattermost·PostgreSQL·Redis 실행
	$(PIPELINE) up -d --build   # Day 19: 이미지 태그가 같으면 코드가 바뀌어도 다시 빌드하지 않아 옛 코드로 돌았다

pipeline-down:    ## [서버] 중지 (데이터 볼륨은 유지)
	$(PIPELINE) down

pipeline-ps:      ## [서버] 상태
	$(PIPELINE) ps

pipeline-tunnel: check-server  ## [Mac] n8n(11510)·Mattermost(11520)·접수 API(11540)를 SSH 터널로 연결
	ssh -N -L 11510:127.0.0.1:11510 -L 11520:127.0.0.1:11520 -L 11540:127.0.0.1:11540 -p $(SERVER_PORT) $(SERVER)

COMPOSE := docker compose -f docker/compose.yaml
TODAY := $(shell date +%Y%m%d)

.PHONY: setup test lint airgap-up airgap-down airgap-check export import

setup:            ## 개발 환경 구성
	uv sync --all-extras

test:             ## 단위 테스트
	uv run pytest -q

lint:
	uv run ruff check src tests

airgap-up:        ## [내부망] 외부 통신이 차단된 네트워크로 실행
	$(COMPOSE) up -d --build

airgap-down:
	$(COMPOSE) down

airgap-check:     ## 외부 차단 + 내부 LLM 접근 확인
	bash scripts/airgap_check.sh

export:           ## [수집망] data/raw → 반출 번들 (Day 3)
	uv run python -m secure_fin_agent.collect.bundle export data/raw data/outbox/bundle-$(TODAY).tar.gz

import:           ## [내부망] 번들 검증 후 반입 (Day 3). 예: make import BUNDLE=data/outbox/bundle-20261125.tar.gz
	uv run python -m secure_fin_agent.collect.bundle import $(BUNDLE) data/inbox

# Day 2 collect, Day 5 index, Day 6 mcp, Day 7 eval 타깃은 구현하면서 추가

# GPU 서버로 코드 동기화. API 키(.env)와 원본 데이터는 절대 보내지 않는다.
# 키는 수집망(Mac)에만 두고, 서버(내부망 역할)는 반입된 번들만 받는다.
SERVER := <user>@<host>
SERVER_PORT := <port>
sync-server:
	rsync -az --delete -e "ssh -p $(SERVER_PORT)" \
	  --exclude .env --exclude .venv --exclude __pycache__ --exclude .pytest_cache \
	  --exclude 'data/raw/*' --exclude 'data/outbox/*' --exclude 'data/inbox/*' \
	  --exclude 'data/processed/*' --exclude 'data/index/*' --exclude 'data/transfer/*' --exclude 'models/*' \
	  ./ $(SERVER):~/secure-fin-agent/

fin-run:          ## 장애 대상 서비스 실행 (http://localhost:8100/docs)
	uv run uvicorn fin_service.main:app --app-dir services/fin_service --port 8100

incident:         ## 장애 주입. 예: make incident N=03
	uv run python -m secure_fin_agent.eval.incidents inject $(N)

incident-reset:   ## 주입한 장애 복구
	uv run python -m secure_fin_agent.eval.incidents reset

incident-list:
	uv run python -m secure_fin_agent.eval.incidents list

incident-verify:  ## 모든 시나리오가 테스트에 잡히는지 검증
	uv run python -m secure_fin_agent.eval.incidents verify

mutation:         ## fin-service 뮤테이션 테스트 (결과: make mutation-results)
	cd services/fin_service && ../../.venv/bin/mutmut run

mutation-results:
	cd services/fin_service && ../../.venv/bin/mutmut results

collect:          ## [수집망] 법령·FRED 수집 → data/raw/
	uv run python -m secure_fin_agent.collect all

transfer:         ## [수집망→내부망] 최신 반출 번들을 서버로 보내고 서버에서 검증·반입
	@B=$$(ls -t data/outbox/bundle-*.tar.gz | head -1); \
	ssh -p $(SERVER_PORT) $(SERVER) 'mkdir -p ~/secure-fin-agent/data/transfer' && \
	scp -q -P $(SERVER_PORT) $$B $$B.sha256 $(SERVER):~/secure-fin-agent/data/transfer/ && \
	ssh -p $(SERVER_PORT) $(SERVER) "cd ~/secure-fin-agent && ~/.local/bin/uv run python -m secure_fin_agent.collect.bundle import data/transfer/$$(basename $$B) data/inbox"

knowledge-docs:   ## 지식베이스 마크다운 일부를 DOCX·PDF·XLSX·PPTX·PNG로 변환
	uv run python scripts/build_knowledge_docs.py

COMPOSE_ENV_FLAG := $(if $(wildcard .env),--env-file .env,)

.PHONY: help up down logs verify-phase0 backend-test backend-lint frontend-check

help:
	@echo "RepoLens 常用命令："
	@echo "  make up            启动 Docker Compose 全部服务"
	@echo "  make down          停止 Docker Compose 服务"
	@echo "  make logs          查看容器日志"
	@echo "  make verify-phase0 执行 Phase 0 容器联调与权限隔离实测验收"
	@echo "  make verify-phase2 运行锁定的 20 题检索基线"
	@echo "  make backend-test  运行后端单元测试"
	@echo "  make backend-lint  运行后端 Ruff 与 Pyright 检查"
	@echo "  make frontend-check 运行前端安全审计、类型检查与构建校验"

up:
	docker compose $(COMPOSE_ENV_FLAG) -f infra/docker-compose.yml up -d --build

down:
	docker compose $(COMPOSE_ENV_FLAG) -f infra/docker-compose.yml down

logs:
	docker compose $(COMPOSE_ENV_FLAG) -f infra/docker-compose.yml logs -f

verify-phase0:
	python3 infra/verify_phase0_runtime.py

backend-test:
	cd backend && uv run pytest tests/unit

backend-lint:
	cd backend && uv run ruff check . && uv run pyright

frontend-check:
	cd frontend && npm audit --audit-level=high && npm run typecheck && npm run build

.PHONY: verify-phase1 verify-phase2 verify-phase3 backend-integration
verify-phase1:
	python3 infra/verify_phase1_runtime.py

verify-phase2:
	python3 infra/verify_phase2_runtime.py

verify-phase3:
	python3 infra/verify_phase3_runtime.py --reuse-builds

backend-integration:
	@test -n "$(DATABASE_URL)" || (echo "Set DATABASE_URL to a dedicated test database"; exit 1)
	cd backend && uv run alembic upgrade head && uv run pytest tests/integration -v

# Works with Docker or Podman: uses `docker compose` if available, else `podman-compose`.
COMPOSE ?= $(shell command -v docker >/dev/null 2>&1 && echo "docker compose" || echo "podman-compose")
TEST_DATABASE_URL ?= postgresql+asyncpg://estoque:estoque@localhost:5433/estoque_test

.PHONY: install up down run migrate test test-unit bench lint format typecheck check

install: ## Install all dependencies (including dev)
	uv sync

up: ## Start API + databases (Docker or Podman; runs migrations)
	$(COMPOSE) up --build

down: ## Stop containers
	$(COMPOSE) down

run: ## Run the API locally with auto-reload (needs the `db` service running)
	uv run alembic upgrade head
	uv run uvicorn app.main:create_app --factory --reload --no-access-log

migrate: ## Apply migrations to the development database
	uv run alembic upgrade head

test: ## Run all tests (starts db_test and migrates it first)
	$(COMPOSE) up -d db_test
	@echo "Waiting for db_test..."; for i in $$(seq 1 30); do \
		$(COMPOSE) exec -T db_test pg_isready -U estoque -d estoque_test >/dev/null 2>&1 && break; sleep 1; \
	done
	DATABASE_URL=$(TEST_DATABASE_URL) uv run alembic upgrade head
	TEST_DATABASE_URL=$(TEST_DATABASE_URL) uv run pytest

bench: ## Compare pessimistic vs optimistic locking under concurrent orders
	$(COMPOSE) up -d db_test
	@echo "Waiting for db_test..."; for i in $$(seq 1 30); do \
		$(COMPOSE) exec -T db_test pg_isready -U estoque -d estoque_test >/dev/null 2>&1 && break; sleep 1; \
	done
	DATABASE_URL=$(TEST_DATABASE_URL) uv run alembic upgrade head
	BENCH_DATABASE_URL=$(TEST_DATABASE_URL) uv run python -m scripts.bench

test-unit: ## Run only tests that do not need a database
	uv run pytest -m "not integration"

lint: ## Lint and check formatting
	uv run ruff check .
	uv run ruff format --check .

format: ## Auto-fix lint issues and format code
	uv run ruff check --fix .
	uv run ruff format .

typecheck: ## Strict type checking
	uv run pyright

check: lint typecheck test ## Everything CI runs

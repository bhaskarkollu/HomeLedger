.DEFAULT_GOAL := help
COMPOSE ?= docker compose
PY ?= python3

.PHONY: help setup env up up-prod down logs ps migrate seed reset-demo indexes shell psql mongosh test lint fmt typecheck backup clean

help: ## Show targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

setup: ## First run: create .env + secrets, build, start, migrate, seed, wait for health
	$(PY) scripts/setup.py

env: ## Create .env from .env.example with a fresh SECRET_KEY
	@test -f .env && echo ".env already exists" || \
	  (sed "s|^SECRET_KEY=.*|SECRET_KEY=$$($(PY) -c 'import secrets; print(secrets.token_urlsafe(48))')|" .env.example > .env && echo "Created .env")

up: env ## Start the dev stack (hot reload, DB ports on localhost)
	$(COMPOSE) up --build -d
	@echo "UI       http://localhost:8000"
	@echo "Swagger  http://localhost:8000/docs"
	@echo "Routes   http://localhost:8000/api/v1/meta/routes"

up-prod: env ## Start without dev overrides
	$(COMPOSE) -f docker-compose.yml up --build -d

down: ## Stop the stack (keeps data volumes)
	$(COMPOSE) down

logs: ## Follow logs
	$(COMPOSE) logs -f --tail=100

ps: ## Show service status
	$(COMPOSE) ps

migrate: ## Apply Postgres migrations and Mongo indexes
	$(COMPOSE) run --rm migrate

seed: ## Create admin/admin and test/test (idempotent)
	$(COMPOSE) run --rm migrate python -m app.cli.seed

reset-demo: ## Wipe and re-create the test user's demo data
	$(COMPOSE) run --rm migrate python -m app.cli.seed --reset-test

indexes: ## Re-create Mongo indexes only
	$(COMPOSE) run --rm web python -m app.db.indexes

shell: ## Shell in the web container
	$(COMPOSE) exec web bash

psql: ## Postgres prompt
	$(COMPOSE) exec postgres psql -U hl homeledger

mongosh: ## Mongo prompt
	$(COMPOSE) exec mongo mongosh homeledger

test: ## Run tests (needs Postgres + Redis: `docker compose up -d postgres redis`)
	TEST_POSTGRES_DSN=postgresql+asyncpg://hl:hl@localhost:5432/homeledger_test $(PY) -m pytest -q
	cd crawler_sandbox && $(PY) -m pytest -q -p no:cacheprovider test_extract.py

lint: ## Lint
	$(PY) -m ruff check .

fmt: ## Format
	$(PY) -m ruff format . && $(PY) -m ruff check --fix .

typecheck: ## Type-check
	$(PY) -m mypy app

backup: ## Dump Mongo and Postgres into ./backups/<timestamp>
	@ts=$$(date +%Y%m%d-%H%M%S); mkdir -p backups/$$ts; \
	$(COMPOSE) exec -T mongo mongodump --archive --gzip --db homeledger > backups/$$ts/mongo.archive.gz; \
	$(COMPOSE) exec -T postgres pg_dump -U hl -Fc homeledger > backups/$$ts/postgres.dump; \
	echo "Backup written to backups/$$ts"

clean: ## Stop and DELETE all data volumes
	$(COMPOSE) down -v

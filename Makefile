.PHONY: configure up down logs status create-admin reset-password dev-up dev-down \
       test test-serial test-all test-unit test-integration test-service test-cov lint format complexity complexity-diff coverage-diff quality \
       migrate migrate-gen migrate-merge seed \
       lint-js test-db-up test-db-down test-db-reset test-ci \
       test-e2e test-e2e-headed test-e2e-debug playwright-install \
       install sync lock help download-model backfill-embeddings embedding-models eval-search rebuild-links rebuild-agent-sessions attribute-unattended-usage ai-usage-rollup reprobe-media issue-trees reindex-fts import-data \
       build bundle bundle-check sbom frontend-build frontend-watch smoke-pg-upgrade smoke-external-db \
       sso-idp-up sso-idp-down sso-idp-reset sso-authentik-up test-sso-idp test-e2e-sso \
       bench-up bench-generate bench-run bench-concurrency bench-mirror bench-compare bench-reset bench-down

# Load environment from .env (if it exists). The shell environment overrides it.
# .env is the only settings file: docker compose reads it for substitution and
# passes it to the containers, and the app reads it when run from a checkout.
-include .env
export
# Make keeps quotes and cuts at '#', so it could export a different key than compose
# reads from .env. Compose and the app read SECRET_KEY from .env themselves.
unexport SECRET_KEY

ifneq ($(wildcard .env.local),)
$(warning .env.local is no longer read. Move its lines into .env and remove the file; see "Upgrading to 0.16.0" in the upgrade guide.)
endif

# =============================================================================
# Specivo Makefile
# =============================================================================
#
# Quick start (first time):
#   make help              # List the documented targets
#   make configure         # Interactive setup wizard
#   make up                # Start all services
#   open http://localhost:9933/
#
# Development (build from source with hot-reload):
#   make dev-up            # Build + start with hot-reload (incl. frontend watcher)
#   make dev-down          # Stop dev services
#   make frontend-build    # One-off build of the frontend bundles (never committed)
#
# Testing:
#   make test-db-up        # Start test DB
#   make test              # Run tests (parallel via xdist, excludes serial)
#   make test-serial       # Run serial-only tests (rate limit, shared state)
#   make test-all          # Run both parallel + serial
#   make test-db-down      # Stop test DB
# =============================================================================

UV = uv
RUN = uv run
SPECIVO_PORT ?= 9933

# Compose command for the targets that run inside the api container
# (download-model, backfill-embeddings, rebuild-links, reindex-fts, import-*). A source checkout
# has docker-compose.dev.yml and talks to the dev stack; a release bundle has
# only docker-compose.yml and talks to the production stack. PROD=1 uses the
# production stack in a checkout too.
# docker-compose.yml refuses to start without SECRET_KEY, POSTGRES_PASSWORD,
# VALKEY_PASSWORD and MEDIA_VALKEY_PASSWORD; the dev overlay sets its own, so the dev commands pass
# placeholders for the substitution (no container ever gets them).
DEV_COMPOSE = SECRET_KEY=dev POSTGRES_PASSWORD=dev VALKEY_PASSWORD=dev MEDIA_VALKEY_PASSWORD=dev docker compose -f docker-compose.yml -f docker-compose.dev.yml
ifeq ($(PROD)$(wildcard docker-compose.dev.yml),docker-compose.dev.yml)
APP_COMPOSE = $(DEV_COMPOSE)
else
APP_COMPOSE = docker compose
endif

help:  ## List the documented targets
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z0-9_-]+:.*?## / {printf "  %-24s %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@echo ""
	@echo "Targets that run in the app containers use: $(APP_COMPOSE)"
	@echo "(the dev stack in a checkout; pass PROD=1 for the production stack)."

# -----------------------------------------------------------------------------
# Setup & Lifecycle
# -----------------------------------------------------------------------------

configure:  ## Interactive setup wizard (writes .env, with a generated SECRET_KEY)
	python3 scripts/configure.py

up:  ## Start all services (production compose file)
	docker compose up -d

down:  ## Stop all services
	docker compose down

logs:  ## Follow the logs of all services
	docker compose logs -f

status:  ## Show the state of all services
	docker compose ps

# Development mode (build from source, hot-reload, direct port 8000).
# The overlay's `frontend` service rebuilds the esbuild bundles into
# ./specivo/static/dist on every change; api waits for its first build.
dev-up:  ## Build from source and start the dev stack with hot-reload (checkout only)
	$(DEV_COMPOSE) build api
	GIT_COMMIT=$$(git rev-parse --short HEAD) $(DEV_COMPOSE) up -d

# Include the dev overlay so its extra services (the frontend watcher) stop too.
dev-down:  ## Stop the dev stack (checkout only)
	$(DEV_COMPOSE) down

# -----------------------------------------------------------------------------
# Admin Management
# -----------------------------------------------------------------------------

create-admin:  ## Create an admin (login=... email=... password=...)
	@test -n "$(login)" || (echo "Usage: make create-admin login=admin email=admin@localhost password=secret" && exit 1)
	docker compose exec api python -m specivo.cli.admin create --login $(login) --email $(email) --password $(password)

reset-password:  ## Reset a user's password (login=... password=...)
	@test -n "$(login)" || (echo "Usage: make reset-password login=admin password=newpass" && exit 1)
	docker compose exec api python -m specivo.cli.admin reset-password --login $(login) --password $(password)

# -----------------------------------------------------------------------------
# Package management (uv)
# -----------------------------------------------------------------------------

install:
	$(UV) sync --all-extras

sync:
	$(UV) sync

lock:
	$(UV) lock

add:
	@echo "Usage: make add p=<package>"
	$(UV) add $(p)

add-dev:
	@echo "Usage: make add-dev p=<package>"
	$(UV) add --group dev $(p)

# -----------------------------------------------------------------------------
# Testing
# -----------------------------------------------------------------------------

test:
	$(RUN) pytest -m 'not serial and not e2e'

test-serial:
	$(RUN) pytest -m serial -n 0

test-all:
	$(RUN) pytest -m 'not serial and not e2e'
	$(RUN) pytest -m serial -n 0

test-unit:
	$(RUN) pytest -m unit

test-integration:
	@status=0; \
	$(RUN) pytest -m 'integration and not serial and not e2e' || status=$$?; \
	$(RUN) pytest -m 'integration and (serial or e2e)' -n 0 || status=$$?; \
	exit $$status

test-service:
	$(RUN) pytest -m service

test-cov:
	@status=0; \
	$(RUN) pytest -m 'not serial and not e2e' --cov=specivo --cov-report= || status=$$?; \
	$(RUN) pytest -m 'serial or e2e' -n 0 --cov=specivo --cov-append --cov-report=html --cov-report=term --cov-report=xml || status=$$?; \
	exit $$status

# E2E (Playwright) — requires test DB running (make test-db-up) and built
# frontend bundles, which every e2e target builds first.
test-e2e: frontend-build
	$(RUN) pytest tests/e2e/ -m e2e -n 0

test-e2e-headed: frontend-build
	$(RUN) pytest tests/e2e/ -m e2e -n 0 --headed --slowmo=300

test-e2e-debug: frontend-build
	PWDEBUG=1 $(RUN) pytest tests/e2e/ -m e2e -n 0 --headed

playwright-install:
	$(RUN) playwright install chromium

# -----------------------------------------------------------------------------
# Frontend bundles (esbuild) — generated into specivo/static/dist/, never
# committed. The Docker image and CI build their own; `make dev-up` runs a
# watcher container. frontend-build uses host npm when available, otherwise a
# Node container (force the container with FRONTEND_BUILD=docker).
# -----------------------------------------------------------------------------

FRONTEND_NODE_IMAGE ?= node:24-slim

frontend-build:
	@if [ "$(FRONTEND_BUILD)" != "docker" ] && command -v npm >/dev/null 2>&1; then \
		cd frontend && npm ci --prefer-offline --no-audit --no-fund && npm run build; \
	else \
		docker run --rm \
			-v "$(CURDIR)/frontend:/src/frontend" \
			-v "$(CURDIR)/specivo/static/dist:/src/specivo/static/dist" \
			-v specivo-frontend-node-modules:/src/frontend/node_modules \
			-w /src/frontend $(FRONTEND_NODE_IMAGE) \
			sh -c "npm ci --prefer-offline --no-audit --no-fund && npm run build"; \
	fi

# Host-Node alternative to the dev watcher container (do not run both at once).
frontend-watch:
	cd frontend && npm ci --prefer-offline --no-audit --no-fund && npm run watch

# -----------------------------------------------------------------------------
# Linting & Formatting
# -----------------------------------------------------------------------------

lint:
	$(RUN) ruff check .
	$(RUN) ruff format --check .
	$(RUN) lint-imports
	$(RUN) python scripts/check_static_rules.py
	$(RUN) mypy specivo/ bench/
	sh scripts/check-action-pins.sh

# ESLint on the frontend sources (frontend/js and the build script). Uses host
# Node, or a Node container when npm is absent (as frontend-build does).
# Violations that predate the gate are listed in frontend/eslint-suppressions.json;
# after fixing one, run `cd frontend && npm run lint:prune` to drop it.
lint-js:
	@if [ "$(FRONTEND_BUILD)" != "docker" ] && command -v npm >/dev/null 2>&1; then \
		cd frontend && npm ci --prefer-offline --no-audit --no-fund && npm run lint; \
	else \
		docker run --rm \
			-v "$(CURDIR)/frontend:/src/frontend" \
			-v specivo-frontend-node-modules:/src/frontend/node_modules \
			-w /src/frontend $(FRONTEND_NODE_IMAGE) \
			sh -c "npm ci --prefer-offline --no-audit --no-fund && npm run lint"; \
	fi

# Informational report of functions above cognitive complexity 15.
complexity:
	$(RUN) complexipy specivo --max-complexity-allowed 15 --failed --ignore-complexity --no-ignore --plain

# The release branch this branch was cut from (newest local release/*).
BASE ?= $(shell git for-each-ref --sort=-committerdate --format='%(refname:short)' 'refs/heads/release/*' | head -1)

# Structure check of the current change only (committed or not) against BASE:
# functions above cognitive complexity 15 that are new or more complex,
# new complexity noqa, and modules over 800 lines that grew. Run it once the
# code and its tests are written, before the first test run. Never fails.
complexity-diff:
	$(RUN) python scripts/complexity_diff.py --base "$(BASE)"

# Coverage of the lines changed since BASE. Needs coverage.xml: run
# `make test-cov` first.
coverage-diff:
	$(RUN) diff-cover coverage.xml --compare-branch=$(BASE) --fail-under=80

# Everything CI checks before the tests: lint, formatting, layer contracts,
# types, the frontend lint, and the complexity report.
quality: lint lint-js complexity

format:
	$(RUN) ruff format .
	$(RUN) ruff check --fix .

# -----------------------------------------------------------------------------
# Database (reads DATABASE_URL, SECRET_KEY, REDIS_URL from env)
# -----------------------------------------------------------------------------

migrate:
	$(RUN) alembic upgrade head

migrate-gen:
	@echo "Usage: make migrate-gen m='migration message'"
	$(RUN) alembic revision --autogenerate -m "$(m)"

migrate-merge:
	$(RUN) alembic merge heads -m "merge_heads"

seed:
	$(RUN) python -m specivo.cli.seed

# -----------------------------------------------------------------------------
# Test infrastructure
# -----------------------------------------------------------------------------

# The test stack shares its Compose project name with the dev stack of the
# same checkout, so --remove-orphans would delete the dev containers. Remove
# only a test-redis container from before the rename to test-valkey, which
# would otherwise keep port 6380.
TEST_COMPOSE = docker compose -f docker-compose.test.yml
define remove-old-test-redis
	@project=$$($(TEST_COMPOSE) config 2>/dev/null | sed -n 's/^name: //p'); \
	old=$$(docker ps -aq --filter "label=com.docker.compose.project=$$project" \
		--filter label=com.docker.compose.service=test-redis); \
	if [ -n "$$old" ]; then echo "Removing the old test-redis container"; docker rm -f $$old >/dev/null; fi
endef

test-db-up:
	$(remove-old-test-redis)
	$(TEST_COMPOSE) up -d --wait

test-db-down:
	$(TEST_COMPOSE) down
	$(remove-old-test-redis)

# Reset test DB: destroy and recreate (clears all leftover data). The migration needs a
# SECRET_KEY to build its settings, and SECRET_KEY is not exported (above): it gets the public
# CI test key, which a fresh test database never uses (no sealed secrets to rewrite). The
# migration is pinned to the test database (TEST_DATABASE_URL, else the test stack's port), so
# a DATABASE_URL from .env or the shell is never migrated with that key.
TEST_MIGRATE = DATABASE_URL="$${TEST_DATABASE_URL:-postgresql+asyncpg://specivo:specivo@localhost:$${SPECIVO_TEST_DB_PORT:-5433}/specivo_test}" \
	SECRET_KEY=ci-test-secret-key-minimum-32-bytes-for-hs256 ALLOW_INSECURE_SECRET_KEY=true
test-db-reset:
	$(TEST_COMPOSE) down -v
	$(remove-old-test-redis)
	$(TEST_COMPOSE) up -d --wait
	$(TEST_MIGRATE) $(RUN) alembic upgrade head

# Compose smoke test of scripts/pg-upgrade.sh: builds the image, installs the stack in a
# scratch directory on PostgreSQL 18, upgrades it to 19 and rolls back. Needs Docker and
# about 2 GB of memory; publishes SMOKE_PORT (9947).
smoke-pg-upgrade:
	docker build -t specivo/specivo:pg-upgrade-smoke .
	docker build --target media -t specivo/specivo:pg-upgrade-smoke-media .
	SPECIVO_VERSION=pg-upgrade-smoke tests/compose/pg_upgrade_smoke.sh

# Compose smoke test of an external database: a PostgreSQL in its own compose project, TLS
# only, a role that is not a superuser, the bundled db turned off. EXT_PG_IMAGE picks the
# major (default pgvector/pgvector:pg18). Publishes SMOKE_PORT (9948).
smoke-external-db:
	docker build -t specivo/specivo:extdb-smoke .
	docker build --target media -t specivo/specivo:extdb-smoke-media .
	SPECIVO_VERSION=extdb-smoke tests/compose/external_db_smoke.sh

# CI: start test DB, run tests, stop DB
test-ci:
	$(remove-old-test-redis)
	$(TEST_COMPOSE) up -d --wait
	$(RUN) pytest -m 'not serial and not e2e' || ($(TEST_COMPOSE) down; exit 1)
	$(RUN) pytest -m 'serial and not e2e' -n 0 || ($(TEST_COMPOSE) down; exit 1)
	$(TEST_COMPOSE) down

# -----------------------------------------------------------------------------
# i18n / Translations
# -----------------------------------------------------------------------------

messages-extract:
	$(RUN) pybabel extract --sort-by-file -F babel.cfg -k _l -k gettext_lazy -k ngettext_lazy:1,2 -o specivo/locale/specivo.pot .

messages-update:
	$(RUN) pybabel update -i specivo/locale/specivo.pot -d specivo/locale -D specivo

messages-compile:
	$(RUN) pybabel compile -d specivo/locale -D specivo

# -----------------------------------------------------------------------------
# Build & Package
# -----------------------------------------------------------------------------

build:
	docker build -t specivo/specivo:dev .
	docker build --target media -t specivo/specivo:dev-media .

bundle:
	@set -e; \
	VERSION=$$(cat VERSION 2>/dev/null || echo "dev"); \
	echo "Building images..."; \
	docker build -t specivo/specivo:$$VERSION .; \
	docker build --target media -t specivo/specivo:$$VERSION-media .; \
	echo "Saving image to tar..."; \
	docker save specivo/specivo:$$VERSION specivo/specivo:$$VERSION-media -o specivo-image.tar; \
	echo "Generating SBOM..."; \
	$(MAKE) --no-print-directory sbom; \
	echo "Creating bundle..."; \
	scripts/make-bundle.sh "$$VERSION" specivo-image.tar specivo-$$VERSION.cdx.json specivo-$$VERSION-bundle.tar.gz; \
	rm -f specivo-image.tar; \
	echo "Bundle created: specivo-$$VERSION-bundle.tar.gz"

# Builds a bundle from dummy inputs and checks its file list and executable bits.
# The bundle's file list is defined once, in scripts/make-bundle.sh.
bundle-check:  ## Check the offline bundle's file list with dummy inputs (no image build)
	scripts/check-bundle.sh

# CycloneDX SBOM of an image built on this machine, with the settings of the
# release workflow (release.yml, job sbom): inventory only, no vulnerability
# data. Scans specivo/specivo:<VERSION> unless IMAGE=... is given. Needs trivy.
# The file is not signed; only the release's SBOM is (docs/deployment.md).
sbom:  ## CycloneDX SBOM of the local image (IMAGE=... overrides specivo/specivo:<VERSION>)
	@set -e; \
	VERSION=$$(cat VERSION 2>/dev/null || echo "dev"); \
	IMG=$${IMAGE:-specivo/specivo:$$VERSION}; \
	rm -f specivo-$$VERSION.cdx.json; \
	trivy image --config trivy.yaml --scanners license --format cyclonedx \
		--output specivo-$$VERSION.cdx.json "$$IMG"; \
	echo "SBOM written: specivo-$$VERSION.cdx.json"

# ---------------------------------------------------------------------------
# Embedding model
# ---------------------------------------------------------------------------

# These run inside the running containers (see APP_COMPOSE above), so they
# work from a release bundle as well as from a checkout. The backfill loads the
# embedding model, so it runs in the container that holds it anyway
# (EMBED_SERVICE; set EMBED_SERVICE=celery-worker with EMBEDDING_QUEUE=celery),
# never in api, whose memory is sized without a model.
EMBED_SERVICE ?= celery-embeddings

download-model:  ## Download the embedding model (~487 MB, checksum-verified) into the data dir (ARGS=--force)
	$(APP_COMPOSE) exec api python -m specivo.cli.download_model $(ARGS)

backfill-embeddings:  ## Rebuild search chunks and embed them (ARGS='--require-model')
	$(APP_COMPOSE) exec $(EMBED_SERVICE) python -m specivo.cli.backfill_embeddings $(ARGS)

embedding-models:  ## Replace the embedding model: list, register, backfill, check, activate, rebuild, drop (ARGS='list')
	$(APP_COMPOSE) exec $(EMBED_SERVICE) python -m specivo.cli.embedding_models $(ARGS)

eval-search:  ## Replay logged searches against a candidate model or mode before a cutover, read-only (ARGS='--candidate-model NAME')
	$(APP_COMPOSE) exec $(EMBED_SERVICE) python -m specivo.cli.eval_search $(ARGS)

rebuild-links:  ## Rebuild the stored links of issues, comments and wiki pages (optionally PROJECT=KEY, ARGS='--restart --force')
	$(APP_COMPOSE) exec api python -m specivo.cli.rebuild_links $(if $(PROJECT),--project $(PROJECT),) $(ARGS)

rebuild-agent-sessions:  ## Build agent sessions from stored usage and windows (dry run; ARGS='--apply [--user LOGIN] [--since DATE]')
	$(APP_COMPOSE) exec api python -m specivo.cli.rebuild_agent_sessions $(ARGS)

attribute-unattended-usage:  ## Give stored unattended usage the one issue its session created (dry run; ARGS='--apply [--since DATE]')
	$(APP_COMPOSE) exec api python -m specivo.cli.attribute_unattended_usage $(ARGS)

ai-usage-rollup:  ## Check the daily AI usage rollup against the entries (ARGS='--rebuild' rebuilds it)
	$(APP_COMPOSE) exec api python -m specivo.cli.ai_usage_rollup $(ARGS)

reprobe-media:  ## Probe again meeting recordings whose metadata probe gave up or found ffprobe unavailable (ARGS=--count)
	$(APP_COMPOSE) exec api python -m specivo.cli.reprobe_media $(ARGS)

issue-trees:  ## Check the issue trees (sub-task hierarchy) against the parent links (ARGS='--fix' repairs them)
	$(APP_COMPOSE) exec api python -m specivo.cli.issue_trees $(ARGS)

reindex-fts:  ## Rebuild FTS vectors (optionally PROJECT=KEY, ARGS=--restart) after a language change
	$(APP_COMPOSE) exec api python -m specivo.cli.reindex_fts $(if $(PROJECT),--project $(PROJECT),) $(ARGS)

import-data:  ## Import a bundle (SOURCE=bundle ARGS='--path /import/x.zip --dry-run'; ARGS=--help for the options)
	$(APP_COMPOSE) exec api python -m specivo.cli.import_data $(if $(SOURCE),--source $(SOURCE),--list-sources) $(ARGS)

# --- SSO test IdP (SSO integration/E2E tests only) ---------------------------
# A disposable Keycloak, and on demand authentik. All state is
# in RAM and every credential is a fixed test value (tests/fixtures/sso/docker-compose.yml).
SSO_IDP_COMPOSE := docker compose -f tests/fixtures/sso/docker-compose.yml

sso-idp-up:  ## Start the disposable Keycloak test IdP on :8033 (checkout only)
	$(SSO_IDP_COMPOSE) up -d --wait

sso-authentik-up:  ## Start Keycloak and the disposable authentik test IdP on :8036 (checkout only)
	$(SSO_IDP_COMPOSE) --profile authentik up -d --wait

sso-idp-down:  ## Stop the test IdPs and discard their data (checkout only)
	$(SSO_IDP_COMPOSE) --profile authentik down -v

sso-idp-reset: sso-idp-down sso-idp-up  ## Recreate the Keycloak test IdP from its realm seed (checkout only)

test-sso-idp:  ## Run the integration tests against the test IdPs (make sso-idp-up / sso-authentik-up; checkout only)
	$(RUN) pytest -m 'sso_idp and not e2e' -n 0

# The IdPs call the E2E server's back-channel logout endpoint from their
# containers (host.docker.internal:9944). Docker Desktop forwards that to the
# host's loopback; on Linux it arrives on the bridge, so the server must listen
# on every interface there. Override with E2E_SERVER_BIND=...
SSO_E2E_BIND := $(if $(filter Linux,$(shell uname -s)),0.0.0.0,127.0.0.1)

test-e2e-sso: frontend-build sso-authentik-up  ## Start the test IdPs, run the SSO browser tests (checkout only)
	E2E_SERVER_BIND=$${E2E_SERVER_BIND:-$(SSO_E2E_BIND)} $(RUN) pytest tests/e2e/test_sso_login.py -m 'e2e and sso_idp' -n 0

# --- Scale benchmark (developer tool, bench/README.md) ------------------------
# Its own stack (compose project spv-bench, PostgreSQL on 127.0.0.1:5495, Valkey on
# :6412, a disk-backed volume). Not part of the test suite or CI. Run the heavy
# targets on an otherwise idle machine; 1/100 needs about 4 GB of memory and disk.
# BENCH_SCALE: 1/100 (default), 1/10, full or a fraction; PROFILE=tuned starts the
# server with BENCH_TUNED. The compose project is pinned: the COMPOSE_* variables this
# Makefile exports from .env must not point these commands at the app's own stack.
BENCH_COMPOSE := env -u COMPOSE_PROJECT_NAME -u COMPOSE_FILE -u COMPOSE_PROFILES \
	docker compose -p spv-bench -f bench/docker-compose.yml
BENCH_SCALE ?= 1/100
BENCH_TUNED ?= -c shared_buffers=1GB -c effective_cache_size=3GB -c work_mem=32MB \
	-c maintenance_work_mem=1GB -c random_page_cost=1.1 -c max_parallel_workers_per_gather=4 \
	-c shared_preload_libraries=pg_stat_statements,auto_explain -c auto_explain.log_min_duration=500ms \
	-c auto_explain.log_analyze=on -c auto_explain.log_buffers=on -c auto_explain.log_nested_statements=on

bench-up:  ## Start the scale benchmark stack (PROFILE=tuned for tuned server settings)
	BENCH_PG_TUNING="$(if $(filter tuned,$(PROFILE)),$(BENCH_TUNED))" $(BENCH_COMPOSE) up -d --wait

# Not dependent on bench-up: an `up` without the PROFILE the stack was started with would recreate the
# server with the other settings.
bench-generate:  ## Migrate, seed and load the benchmark dataset into the running stack (BENCH_SCALE=1/100; ARGS='--seed 7')
	$(RUN) python -m bench generate --scale $(BENCH_SCALE) $(ARGS)

bench-run:  ## Time the service calls per reader, warm and cold, into bench/results/ (ARGS='--only search')
	$(RUN) python -m bench run $(ARGS)

bench-concurrency:  ## Simulated users over HTTP against the app (ARGS='--users 30 --duration 60 --into FILE')
	$(RUN) python -m bench concurrency $(ARGS)

bench-mirror:  ## Load check of issue mirroring on an empty bench database (ARGS='--plans-only --out FILE')
	$(RUN) python -m bench mirror $(ARGS)

bench-compare:  ## Diff two result files, exit 1 on a regression (A=old.json B=new.json ARGS='--threshold 0.25')
	@test -n "$(A)" -a -n "$(B)" || (echo "Usage: make bench-compare A=old.json B=new.json" && exit 1)
	$(RUN) python -m bench compare $(A) $(B) $(ARGS)

bench-reset:  ## Empty the benchmark database (drop and recreate it), keeping the stack
	$(BENCH_COMPOSE) exec -T bench-db sh -c 'dropdb -U specivo --force specivo_bench && createdb -U specivo specivo_bench && psql -q -U specivo -d specivo_bench -f /docker-entrypoint-initdb.d/01-extensions.sql'

bench-down:  ## Stop the benchmark stack and delete its volume (all its data)
	$(BENCH_COMPOSE) down -v

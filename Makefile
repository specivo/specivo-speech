# Specivo Speech: development commands. `make help` lists them.
#
# Ports (local machine):  dev API 8037, dev realtime 8038, dev PostgreSQL 5454,
#                         test PostgreSQL 5455, test S3 server 9455, test PgBouncer 5456.

RUN = uv run --frozen
# The extras of the development environment: the API, the local profile's SQLite driver, the S3
# client, the CPU engines (mocked in the tests, but imported), OpenTelemetry (its tests) and the
# dev tools.
EXTRAS = --extra server --extra local --extra s3 --extra daemon-cpu --extra otel --extra dev

# PostgreSQL image of the test and dev stacks.
SPECIVO_SPEECH_PG_IMAGE ?= postgres:19
export SPECIVO_SPEECH_PG_IMAGE

TEST_COMPOSE = docker compose -p specivo-speech-test -f deploy/test/compose.yml
DEV_COMPOSE = docker compose -p specivo-speech-dev -f deploy/local/compose.yml -f deploy/local/compose.postgres.yml
# Optional dev services: make dev-up PROFILES="--profile realtime --profile daemon"
PROFILES ?=

# The test database (deploy/test/compose.yml). Override to use another server.
TEST_DB_ENV = ENVIRONMENT=$${ENVIRONMENT:-development} DATABASE_URL=$${DATABASE_URL:-postgresql://localhost:5455/transcribe} \
	DATABASE_USER=$${DATABASE_USER:-transcribe} DATABASE_PASSWORD=$${DATABASE_PASSWORD:-devpassword}
# PgBouncer's pool mode for test-pgbouncer: transaction or session.
PGBOUNCER_MODE ?= transaction

# Version from pyproject.toml: the one version source.
VERSION := $(shell sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | head -1)
# Image target of trivy-image and sbom: api, cpu or cuda.
TARGET ?= cpu

# The release branch this branch was cut from (newest local release/*).
BASE ?= $(shell git for-each-ref --sort=-committerdate --format='%(refname:short)' 'refs/heads/release/*' | head -1)

.PHONY: help install lint format test test-pgbouncer test-db-up test-db-down dev-up dev-down \
	dev-key supply-chain licence-check third-party-notices sandbox-test complexity complexity-diff ty-baseline trivy-fs trivy-image sbom openapi openapi-compat transcript-schema time-map-schema coverage-doc \
	dev-models-dir compose-smoke compose-smoke-local compose-smoke-cpu-server

help:  ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | sed 's/:.*## /\t/' | expand -t 18

install:  ## Install the dev environment into .venv (server, CPU engines, dev tools)
	uv sync --frozen $(EXTRAS)

lint:  ## ruff, ruff format --check, ty, import-linter, generated files up to date, supply chain, licences, /v1 compatible (openapi-compat)
	$(RUN) ruff check .
	$(RUN) ruff format --check .
	$(RUN) ty check
	$(RUN) lint-imports
	$(RUN) python -m specivo_speech.api.v1.openapi --check
	$(RUN) python -m specivo_speech.transcript.schema --check
	$(RUN) python -m specivo_speech.core.timemap_schema --check
	$(RUN) python -m specivo_speech.registry.coverage --check
	@$(MAKE) --no-print-directory supply-chain
	@$(MAKE) --no-print-directory licence-check
	@$(MAKE) --no-print-directory openapi-compat

# /v1 may only grow between releases: schemas/openapi-v1.json against the one at the last
# release tag (oasdiff breaking + the removal scan), the same script as the ci.yml job
# openapi-compat. Skips (exit 0) without oasdiff or jq, or without an earlier tag; warns
# when oasdiff is not the version in scripts/oasdiff.pin. OPENAPI_BASE=vX.Y.Z picks the tag.
OPENAPI_BASE ?=
openapi-compat:  ## /v1 only grew since the last release tag (oasdiff; skips when not installed)
	@scripts/openapi_compat.sh $(if $(OPENAPI_BASE),--base "$(OPENAPI_BASE)")

openapi:  ## Regenerate schemas/openapi-v1.json from the /v1 routers
	$(RUN) python -m specivo_speech.api.v1.openapi

transcript-schema:  ## Regenerate schemas/speech-transcript-1.json from transcript/v1.py
	$(RUN) python -m specivo_speech.transcript.schema

time-map-schema:  ## Regenerate schemas/speech-time-map-1.json from core/timemap.py
	$(RUN) python -m specivo_speech.core.timemap_schema

coverage-doc:  ## Regenerate docs/operators/language-coverage.md from the built-in catalogue
	$(RUN) python -m specivo_speech.registry.coverage

format:  ## Fix lint findings that ruff can fix, and format
	$(RUN) ruff check --fix .
	$(RUN) ruff format .

test:  ## The test suite against the test database (make test-db-up first; starts the S3 server)
	@echo "Test database: $(TEST_DB_ENV)" | sed 's/DATABASE_PASSWORD=[^ ]*/DATABASE_PASSWORD=***/'
	$(TEST_COMPOSE) up -d --wait test-s3
	$(TEST_DB_ENV) $(RUN) pytest -q $(ARGS)

# Starts test-db and PgBouncer itself and takes the whole test stack down afterwards (also
# test-db-up's): run it on its own. Needs 10 GB free (PGBOUNCER_MIN_FREE_GB).
test-pgbouncer:  ## The tests marked pgbouncer through PgBouncer on :5456 (PGBOUNCER_MODE=transaction|session)
	PGBOUNCER_MODE=$(PGBOUNCER_MODE) PYTEST_ARGS="$(ARGS)" scripts/test-pgbouncer.sh

# The compose profiles end to end: a fresh start, a transcript, a restart, cleanup. Each run
# has its own compose project and free ports. cpu-server needs its image first (see the script).
compose-smoke-local:  ## Smoke test of deploy/local: builds api and cpu, transcript, restart (SMOKE_ARGS=--keep|--data-dir)
	python3 scripts/compose_smoke.py local $(SMOKE_ARGS)

compose-smoke-cpu-server:  ## Smoke test of deploy/cpu-server from SPECIVO_SPEECH_IMAGE:IMAGE_TAG (SMOKE_IMAGE_TAG, SMOKE_ARGS)
	python3 scripts/compose_smoke.py cpu-server --image-tag $(or $(SMOKE_IMAGE_TAG),smoke-cpu) $(SMOKE_ARGS)

compose-smoke: compose-smoke-local compose-smoke-cpu-server  ## Both profiles

test-db-up:  ## Start the test PostgreSQL on localhost:5455 (TLS on) and the S3 server on :9455 (tmpfs)
	$(TEST_COMPOSE) up -d --wait

test-db-down:  ## Stop and remove the test PostgreSQL (and PgBouncer, if a run left it)
	$(TEST_COMPOSE) --profile pgbouncer down -v

# The dev stack's models directory (deploy/local/models unless MODELS_HOST_DIR is set):
# created, and on Linux given to uid 10005 (the containers' user) by a throw-away
# container, so no sudo is needed. Docker Desktop (macOS) maps ownership itself.
DEV_MODELS_DIR = $(CURDIR)/deploy/local/models
dev-models-dir:
	@if [ -z "$$MODELS_HOST_DIR" ]; then \
		mkdir -p "$(DEV_MODELS_DIR)"; \
		if [ "$$(uname)" = Linux ] && [ "$$(stat -c %u "$(DEV_MODELS_DIR)")" != 10005 ]; then \
			docker run --rm -v "$(DEV_MODELS_DIR):/models" "$(SPECIVO_SPEECH_PG_IMAGE)" chown 10005:10005 /models; \
		fi; \
	fi

dev-up: dev-models-dir  ## Start the dev stack: PostgreSQL :5454, API :8037 (PROFILES for realtime, daemon)
	$(DEV_COMPOSE) $(PROFILES) up -d --build

# Prints the key once; the database keeps only its hash. Key names are unique within a
# tenant, so each run makes a new key dev-admin-<timestamp>; a NAME=... that exists is
# refused. The dev key is the tenant's admin and the deployment's operator (/v1/admin/status).
NAME ?= dev-admin-$(shell date +%Y%m%d%H%M%S)
dev-key:  ## New admin + operator key of tenant "dev" (created when missing); label dev-admin-<timestamp>, or NAME=...
	$(DEV_COMPOSE) run --rm --no-deps migrate specivo-speech keys create --tenant dev --create-tenant --name "$(NAME)" --scopes admin --operator

dev-down:  ## Stop the dev stack (volumes are kept)
	$(DEV_COMPOSE) --profile realtime --profile daemon down

supply-chain:  ## Lock hashes, action pins and image digests (scripts/check_supply_chain.py), and uv.lock current
	$(RUN) python scripts/check_supply_chain.py
	uv lock --check

# Licences of the locked dependencies (scripts/licences.toml: the recorded SPDX expressions,
# the allowlist and its named exceptions; docs/development/licences.md). Reads only uv.lock and
# that file, plus the installed packages' declared licences, so it needs no network.
licence-check:  ## Every locked dependency's licence is allowed, and THIRD-PARTY-NOTICES.md is current
	$(RUN) python scripts/third_party.py check
	$(RUN) python scripts/third_party.py notices --check

third-party-notices:  ## Regenerate THIRD-PARTY-NOTICES.md from uv.lock and scripts/licences.toml
	$(RUN) python scripts/third_party.py notices

# The media sandbox inside the api image (Linux kernel of the Docker host): Landlock and
# the seccomp filter, under Docker's default seccomp profile. SECCOMP=unconfined runs it
# without the container's own filter.
SANDBOX_IMAGE ?= specivo-speech-sandbox-test
SECCOMP ?=
# pytest for the in-image run: wheels only, no dependency resolution, pinned by hash
# (tests/sandbox-requirements.txt, uv.lock's versions and hashes).
sandbox-test:  ## The media sandbox tests in the api image (SECCOMP=unconfined: without Docker's profile)
	docker build --target api -t $(SANDBOX_IMAGE) .
	docker run --rm $(if $(SECCOMP),--security-opt seccomp=$(SECCOMP)) --cap-drop ALL --security-opt no-new-privileges:true \
		--tmpfs /tmp:exec -v "$(CURDIR)/tests:/w/tests:ro" $(SANDBOX_IMAGE) sh -c \
		'python "$$(ls /usr/local/lib/python3*/ensurepip/_bundled/pip-*.whl)/pip" install -q --no-cache-dir --only-binary=:all: --no-deps --require-hashes --target /tmp/pt -r /w/tests/sandbox-requirements.txt && PYTHONPATH=/tmp/pt:/w python -m pytest -q -c /dev/null --noconftest -p no:cacheprovider /w/tests/test_media_sandbox.py'

complexity:  ## Functions above cognitive complexity 15 in the whole package (complexipy)
	-$(RUN) complexipy src/specivo_speech --failed --sort desc --plain

# Structure check of the current change only (committed or not) against BASE:
# functions above cognitive complexity 15 that are new or more complex, new
# complexity noqa, modules over 800 lines that grew. Run it once the code and its
# tests are written, before the first test run. Never fails.
complexity-diff:  ## Structure check of this change against BASE (a report, never fails)
	-$(RUN) python scripts/complexity_diff.py --base "$(BASE)"

ty-baseline:  ## Rewrite ty-baseline.json after fixing baselined type diagnostics
	$(RUN) ty check --update-baseline

trivy-fs:  ## Trivy scan of the repository (lockfile, Dockerfile, secrets)
	trivy fs --scanners vuln,misconfig,secret .

trivy-image:  ## Local release gate: build TARGET (default cpu) for linux/amd64 and scan it
	docker buildx build --platform linux/amd64 --target $(TARGET) --load \
		-t specivo-speech-release-scan:local .
	trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed \
		--exit-code 1 specivo-speech-release-scan:local

# CycloneDX SBOM of an image built on this machine: inventory only, no vulnerability
# data. Scans specivo/specivo-speech:<VERSION>-<TARGET> unless IMAGE=... is given.
# The file is not signed.
sbom:  ## CycloneDX SBOM of a local image (IMAGE=... overrides the default name)
	@set -e; \
	IMG=$${IMAGE:-specivo/specivo-speech:$(VERSION)-$(TARGET)}; \
	OUT=specivo-speech-$(VERSION)-$(TARGET).cdx.json; \
	rm -f $$OUT; \
	trivy image --config trivy.yaml --scanners license --format cyclonedx --output $$OUT "$$IMG"; \
	echo "SBOM written: $$OUT"

# AGENTS.md: Specivo Speech

Guide for coding agents and contributors working in this repository.

Self-hosted speech-to-text HTTP service: batch transcription of audio and video files
(a daemon that claims files from PostgreSQL) and realtime recognition of short phrases
(a separate worker with one pinned model). Package `specivo_speech`, command
`specivo-speech`. Status: early; the code is being restructured step by step.

## Layout

`src/specivo_speech/`: `api/` (FastAPI app, routers, ORM and schemas), `core/` (settings,
keys, errors), `store/` (migration runner, SQL migrations, daemon connections), `queue/`
(file claims, heartbeats, retries), `registry/` (model registry, weight fetch), `engines/`
(GigaAM, WhisperX, model manager), `media/`, `transcript/`, `realtime/`, `workers/`
(batch daemon), `cli/`. Tests in `tests/` run against a real PostgreSQL with the ML
libraries mocked.

Rules:

- **Settings:** every environment variable is read in `core/settings.py` and nowhere
  else. Secrets are `SecretStr` fields, so no settings `repr()` shows them; database
  connections use `database_url` (built with `URL.create`) or `psycopg_params()`
  (keyword arguments), never a hand-formatted connection string.
- **Command:** each `specivo-speech` subcommand has its own argparse parser; `--help`
  must not start a process or connect to the database.
- **Migrations:** plain SQL files `store/migrations/NNN_name.sql`, applied in order by
  `specivo-speech migrate` (or on start) and recorded with a checksum. Until the first
  release is published, the schema is one initial migration (`001_initial.sql`) and
  schema changes are made in it, in place; dev and test databases must be recreated
  after a schema change (`make dev-down` and remove the dev volumes; `make
  test-db-down`). From the first published release on, an applied migration is never
  edited: every change is a new migration with the next number.
- **Imports:** checked by import-linter (`[tool.importlinter]` in `pyproject.toml`):
  `transcript` imports nothing from `store` or `api`; `engines` import only `core` and
  `registry`; `api` never imports an engine; `core` imports nothing else of the package.

## Build and test

Python 3.13 (`.python-version`; 3.14 is blocked by WhisperX and GigaAM pins), `uv`,
PostgreSQL 19 (`SPECIVO_SPEECH_PG_IMAGE` overrides the image of the test and dev stacks).

```
make install                  # .venv with server, daemon-cpu and dev extras
make lint                     # ruff check, ruff format --check, ty check, lint-imports
make format                   # ruff --fix and ruff format
make test-db-up               # test PostgreSQL on localhost:5455 (tmpfs, project specivo-speech-test)
make test                     # the whole suite; ARGS="tests/test_x.py" for a part
make test-db-down
make dev-up / dev-down        # dev stack (project specivo-speech-dev); PROFILES="--profile realtime --profile daemon"
make dev-key [NAME=..]        # a new admin key for the dev stack, each run a new client (keys only via `specivo-speech keys`)
make complexity               # cognitive complexity of the whole package (complexipy)
make complexity-diff          # structure check of this change against the base branch
make trivy-fs                 # Trivy: lockfile, Dockerfile, secrets
make trivy-image [TARGET=api] # build the image and scan it, as the release gate does (large)
make sbom [TARGET=..] [IMAGE=..]  # CycloneDX SBOM of a local image
```

- **Structure check before tests:** once a change and its tests are written, run
  `make complexity-diff` and fix what will snowball (functions above cognitive
  complexity 15 that the change added or made worse, copy-paste, modules past ~800
  lines that grew, new complexity noqa) before running tests.
- **Types:** `ty check` with a baseline of older code's diagnostics
  (`ty-baseline.json`); new diagnostics fail. Suppress with `# ty: ignore[rule]`, never
  a bare `# type: ignore`. After fixing baselined ones, `make ty-baseline`. The
  baseline only shrinks.
- **Ruff** keeps `C90` (max 15) and `PLR09` on; older modules that break them are
  listed in `per-file-ignores`. Remove an entry when its module is rewritten; never add
  one for new code.
- One test run at a time on a machine; stop the test database when done.
- Docker: one `Dockerfile` with targets `api`, `cpu`, `cuda`; compose examples in
  `deploy/` (`local`, `cpu-server`, `gpu-vm`, `test`). No weights at build time, no
  tokens as build arguments.

Ports on a development machine: dev API 8037, dev realtime 8038, dev PostgreSQL 5454,
test PostgreSQL 5455. Containers listen on 8000.

## Contributing

- Never commit secrets or real environment files (only `.env.example` with
  placeholders), and nothing that identifies a private deployment: host names, IP
  addresses, local paths, personal data. Review your diff for these before committing.
- Test sample data: synthetic, English and neutral; Thai (`th`, `Asia/Bangkok`) as the
  second-language example. No real recordings, no model weights.
- Conventional commits (`feat:`, `fix:`, `refactor:`, `build:`, `ci:`, `test:`,
  `docs:`, `chore:`).
- Work on a branch; do not push, tag or open pull requests unless asked to.

## Complete work

- `make complexity-diff`, `make lint` and the tests the change can affect, all green.
- Describe user-facing changes: what changed for users and operators, new settings and
  defaults, and the steps an upgrade needs.

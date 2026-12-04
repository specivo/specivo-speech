# Changelog

All notable changes to Specivo Speech are listed here, one line per change. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). The HTTP API (`/v1`) and the transcript
format are versioned on their own; breaking changes to either are called out here.

## [0.1.0] - 2026-12-04

First public release.

### Added

- Added the HTTP API `/v1` for files, transcription jobs, job status, cancellation and transcripts, with one error shape, request ids, idempotency keys and scoped API keys per tenant.
- Added the OpenAPI document `schemas/openapi-v1.json`; from this release on, `/v1` only gains fields, endpoints and values.
- Added transcript format version 1 with a JSON Schema (`schemas/speech-transcript-1.json`) and VTT, SRT and text exports.
- Added a job queue in PostgreSQL with leases, heartbeats, hand-back on shutdown, lease recovery and separate `media` and `inference` worker pools.
- Added a blob store for media and transcripts on a local directory or S3-compatible storage, with an orphan sweep.
- Added a media worker that runs ffmpeg and ffprobe with format whitelists, time and size limits and a Landlock sandbox (`MEDIA_SANDBOX`).
- Added a stage pipeline (voice activity, recognition, alignment, diarization) with checkpoints, per-stage retries and cancellation.
- Added stage adapters for faster-whisper, GigaAM, wav2vec2 aligners, pyannote and Silero VAD, with long files split by a core chunk planner.
- Added a YAML model catalogue with pinned weights, `specivo-speech models install | verify | list`, `GET /v1/capabilities` and a planner with `ROUTING_RULES`.
- Added `MODELS_DIR`, one host directory the operator chooses for every model, mounted into the containers (`MODELS_HOST_DIR`, `MODELS_READ_ONLY`).
- Added `GET /v1/admin/status` for operators: database, blob store, queue pools and workers with their models.
- Added compose examples for a local machine, a CPU server and a GPU machine.
- Added a release workflow that gates images with Trivy and attaches signed CycloneDX SBOMs and build provenance to each GitHub release; container images are not published yet.

### Security

- Non-commercial and unlicensed catalogue models install only with `--accept-licence <model_id>`.
- The service refuses to start when anyone but the operator can change `MODELS_DIR` or `MODELS_OVERLAY_DIR`.
- Upgraded dependencies with known HIGH and CRITICAL vulnerabilities; the remaining accepted findings are listed with reasons in `.trivyignore`.

### Internal

- One Alembic baseline migration; deployments start with an empty database.

# Changelog

All notable changes to Specivo Speech are listed here, one line per change. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). The HTTP API (`/v1`) and the transcript
format are versioned on their own; breaking changes to either are called out here.

## [0.2.0] - 2026-12-05

Contracts: `/v1` and transcript format version 1 only gained fields, endpoints and values; nothing
was removed or renamed. The new time map format starts at version 1. The 0.1.0 realtime routes
under `/api/v1/recognize` are deprecated and are removed in 0.3.0. Three new migrations
(`0002`–`0004`); see [Upgrading to 0.2.0](docs/upgrading.md).

### Added

- Added `POST /v1/recognize` on the realtime worker, with the `/v1` key check and error body, several pinned models (`REALTIME_MODELS`) and a usage record per answered call.
- Added webhooks: `/v1/webhook-endpoints`, `/v1/webhook-deliveries`, the `webhooks` scope and signed `job.succeeded`, `job.failed` and `job.cancelled` events (Standard Webhooks) with retries.
- Added conversion jobs (`POST /v1/conversions`) with the `playback`, `playback-aac`, `recognition` and `archive` presets and verified outputs.
- Added edit jobs (`POST /v1/edits`) that silence, beep or cut time ranges, verify the output and can delete the source.
- Added the time map format `speech-time-map` version 1 for conversions and edits, with a JSON Schema (`schemas/speech-time-map-1.json`).
- Added retention: `expires_at` on files, transcripts and jobs, `RETENTION_*` defaults and caps, per-tenant periods, `ttl_seconds` on uploads and `retention.transcript_days` on transcriptions.
- Added `DELETE /v1/transcripts/{id}`, and `410 transcript_expired` / `transcript_deleted` for transcripts that are gone.
- Added deletion receipts for every deletion: `GET /v1/deletion-receipts/{id}` and a `Deletion-Receipt` header on deletes.
- Added the `specivo-speech housekeeper` process: retention sweeps, the blob sweep and webhook delivery.
- Added `specivo-speech tenants purge NAME --yes` to delete a tenant and all its data.
- Added `specivo-speech retention backfill [--dry-run]` to date files, transcripts and job records stored before 0.2.0.
- Added a language identification stage, the request options `language_candidates` and `code_switching: segments` (per-chunk routing), and language warnings.
- Added the language coverage table to `GET /v1/capabilities` and `docs/operators/language-coverage.md`.
- Added a model pool to the inference daemon: memory budgets, warm models (`WARM_MODELS`), eviction and claim affinity.
- Added `decode_mb` per device to the model catalogue and `GET /v1/capabilities`.
- Added `MEDIA_MAX_OUTPUT_BYTES`, the size limit of conversion and edit outputs.
- Added the documentation site at https://specivo.io/docs/specivo-speech/.

### Changed

- `language: auto` now routes the detected language to its own recogniser; pin `models.recognition` to keep one model.
- The realtime worker's `/readyz` is ready only when every pinned model is loaded and warmed up.
- Catalogue memory figures are measured again on CPU: `memory_mb` is the loaded model, `decode_mb` a job's working memory.
- `MODEL_IDLE_UNLOAD_SECS` applies to each model instead of the whole worker.
- `TORCH_NUM_THREADS` applies to the whole daemon and realtime process.
- The default `cpu` image carries every CPU engine (`CPU_ENGINE_EXTRA=daemon-cpu`).
- `.env.example` no longer sets `DEVICE` or `COMPUTE_TYPE`; each image sets its own.
- The `cpu-server` example gives the daemon 10g and an 8600 MB budget, and the realtime worker 3500m and 2300 MB.
- `deploy/local` runs the housekeeper in every stack and checks the realtime worker's `/readyz`.
- `DELETE /v1/files/{id}` also deletes the file's conversions, and deleted files keep no name, `client_ref`, metadata or hash.
- Key checks take one read, and only accepted keys update their last use.
- A saturated database pool answers 503 `busy` instead of 500.
- IPv4-mapped client addresses match IPv4 key networks; `::/0` no longer matches IPv4 clients.
- A realtime call answered 504 writes a usage record.
- An invalid setting ends every command with one line per variable and exit code 2, instead of a traceback.

### Deprecated

- `POST /api/v1/recognize`, `GET /api/v1/recognize/health` and `GET /api/v1/recognize/status` send a `Deprecation` header and are removed in 0.3.0; use `POST /v1/recognize`.
- `REALTIME_MODEL` is deprecated; use `REALTIME_MODELS`.

### Removed

- The daemons no longer deliver webhooks or sweep blobs; `WEBHOOK_DELIVERY_ENABLED` and `BLOB_SWEEP_*` are read by the housekeeper only.

### Fixed

- Fixed the default `cpu` image, which had no voice activity model and could run no batch job.
- Fixed the `cpu-server` realtime worker loading its model on CUDA.
- Fixed the Thai large Whisper model dropping the end of speech that fills a 30 s window; it gets chunks of at most 20 s, and `max_chunk_ms` now sets a model's chunk length.
- Fixed an out-of-memory retry that could decode more chunks at once than `WHISPER_BATCH_SIZE`.

### Security

- Webhook URLs must be `https` and resolve to public addresses, unless the operator allows a network in `EGRESS_ALLOW_CIDRS`; metadata addresses are always refused.
- Webhook secrets are stored sealed with `SPEECH_SECRET_KEY`.
- Only the housekeeper makes outbound requests; the inference daemon runs without egress.

### Internal

- New migrations `0002_webhooks`, `0003_deletion_receipts` and `0004_retention`.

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

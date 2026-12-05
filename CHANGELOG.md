# Changelog

All notable changes to Specivo Speech are listed here, one line per change. The format
follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/). The HTTP API (`/v1`) and the transcript
format are versioned on their own; breaking changes to either are called out here.

## [0.3.0] - 2026-12-05

Contracts: `/v1` only gained fields, endpoints, headers and values; nothing in `/v1` was removed
or renamed, and the transcript format is unchanged. The deprecated 0.1.0 realtime routes under
`/api/v1/recognize` are removed. Five new migrations (`0005`–`0009`), and each process should
now connect as a database role of its own; see [Upgrading to 0.3.0](docs/upgrading.md).

### Added

- Added tenant and key quotas, request rate limits with the IETF `RateLimit` headers, and admission control at submit and retry (429 `rate_limited`, `queue_full` and `quota_exceeded`, 413 `too_large` with `details.quota`).
- Added `GET /v1/usage` and `GET /v1/quotas`, and the `tenants quotas`, `tenants usage` and `keys limit` commands.
- Added priority ageing (`PRIORITY_AGING_MINUTES`) and a per-tenant running limit (`TENANT_MAX_RUNNING_JOBS`) to the job queue.
- Added a throttle on failed key lookups per client address (`AUTH_FAILURES_PER_MINUTE`, `AUTH_FAILURE_BURST`).
- Added Prometheus metrics, health and readiness probes for every process on `METRICS_PORT`, and `GET /metrics` on the service ports for operator keys.
- Added JSON logs with request and job ids (`LOG_FORMAT`), and optional OpenTelemetry tracing across the API and workers (the `otel` extra, `OTEL_ENABLED`).
- Added an example Prometheus configuration, alert rules and Grafana dashboard in `deploy/observability/`.
- Added `queued_audio_secs` and `oldest_wait_secs` per pool to `GET /v1/admin/status`, and `wait_ms` to the `claimed` job event.
- Added an audit log of operator and security actions: `GET /v1/admin/audit-log`, `specivo-speech audit list` and `audit retention`.
- Added a database role per process: `specivo-speech roles list|sql|grant`, `DB_ROLE_PREFIX` and `SPEECH_DB_PASSWORD_*`.
- Added the `specivo-speech doctor` command, which checks a deployment's hardening.
- Added per-job webhook endpoints (`webhook_endpoint_id`) and a tenant default endpoint (`default`).
- Added the `job.deleted`, `file.deleted` and `file.expiring` webhook events.
- Added immediate revocation of a rotated webhook secret (`revoke_previous`, `POST /v1/webhook-endpoints/{id}/revoke-previous-secret`).
- Added a send limit on webhook test and redeliver (`WEBHOOK_SENDS_PER_MINUTE`).
- Added per-tenant webhook egress allowances (`tenants set --egress-allow`, `EGRESS_TENANT_DEFAULT`).
- Added tenant turns in the media pool (`CLAIM_TENANT_TURNS`).
- Added conversion preset availability to `GET /v1/capabilities` (`conversion_presets`), and `preset_unavailable` instead of `unsupported_input` when ffmpeg lacks an encoder.
- Added `GET /v1/edits/{id}/time-map`, which composes the time maps of a chain of conversions and edits.
- Added edit operations by transcript segment (`transcript_id` with `segment_ids`).
- Added `result.transcript_expires_at` on transcription jobs and in `job.succeeded`.
- Added `measured_as` to the catalogue's device figures and `GET /v1/capabilities`, for figures copied from another model of the same class.
- Added `GET /v1/recognize/status` on the realtime worker and the `REALTIME_SHARED_GATE` option.
- Added settings for the API and realtime database pools (`API_DB_POOL_*`, `REALTIME_DB_POOL_*`).
- Added `SPEECH_DATA_DIR` for one host folder of stored data.
- Added a remote GPU pool compose file (`deploy/gpu-vm/compose.pool.yml`) with example host units, and `IDLE_EXIT_AFTER_SECS`.
- Added probe-port health checks to the daemons, media worker and housekeeper in every profile.
- Added operator pages for the data directory, the GPU machine, a hardening checklist and the doctor command.
- Added NOTICE, THIRD-PARTY-NOTICES.md, SECURITY.md, CONTRIBUTING.md and a code of conduct; the images now carry the licence and notice files.
- Added a licence check of all locked dependencies to `make lint` and CI (`make licence-check`, `make third-party-notices`).
- Added a DCO sign-off check on pull requests.
- Added `make openapi-compat` (also run by `make lint`), the CI `/v1` compatibility check run locally.
- Added `make supply-chain` (lock hashes, action pins and image digests, part of `make lint`) and `make sandbox-test`.

### Changed

- Keys that carry `rate_limits` are now limited instead of refused with 403 `forbidden`.
- New defaults: at most 1000 queued jobs per tenant (`TENANT_MAX_QUEUED_JOBS`), failed-key throttling on, and priority ageing on (30 minutes).
- The realtime worker shares each model's waiting room fairly between tenants and hands the model to tenants in turn.
- Conversions fill timestamp gaps with silence and count usage from decoded samples.
- Models whose weights' licence is unknown are marked `experimental`; the Galician aligner is recorded as Apache-2.0.
- Catalogue figures copied from another model now show `measured: false` with `measured_as`.
- GigaAM's CPU decode memory is 950 MB and scales with a `GIGAAM_BATCH_SIZE` above 4, which now must be 1 to 256.
- The `cpu-server` example sets the realtime budget to 2400 MB and gives `SPEECH_SECRET_KEY` only to the API and the housekeeper.
- The compose examples run each service as its own database role with `MIGRATE_ON_START=false`; a one-off `migrate` service runs the migrations and the role grants.
- `DELETE /v1/jobs/{id}` always returns a `Deletion-Receipt`.
- Webhook deliveries carry `file_id` for `file.*` events, and `GET /v1/webhook-deliveries` filters by it.
- A failed job is logged with the exception types of its stack, never their messages.
- The model memory budget reads the limit of the whole cgroup hierarchy, so a systemd `MemoryMax=` is found.
- The `cpu` image sets `MALLOC_ARENA_MAX=2` and `MALLOC_TRIM_THRESHOLD_=131072`.

### Removed

- Removed the deprecated 0.1.0 realtime routes `POST /api/v1/recognize`, `GET /api/v1/recognize/health` and `GET /api/v1/recognize/status`; use `POST /v1/recognize`, `GET /readyz` and `GET /v1/recognize/status`.

### Fixed

- Fixed the media worker not starting from the `api` image, which had no numpy.
- Fixed expiry, key last-use and purge checks to use the database's clock, so clock skew between service hosts and the database no longer shifts them.
- Fixed the daemons checking webhook, egress, blob sweep and job routing settings they do not use; an invalid value there no longer stops them.
- Fixed GigaAM capping the whole process to 2 torch threads.
- Fixed `doctor`'s ffmpeg version check, which the media runner refused.
- Fixed concurrent creates passing `WEBHOOK_MAX_ENDPOINTS_PER_TENANT`.
- Fixed the language shown for the Norwegian Bokmål aligner in MODELS.md.

### Security

- Media tools run under a seccomp filter as well as Landlock: no sockets, no new processes, signals only to themselves; `MEDIA_SANDBOX=required` refuses to start without it.
- Audit rows are append-only for every service role and expire only through the housekeeper's `audit_log_expire` (365 days by default).
- Logs, metrics and spans never carry transcript text, file names, client references, metadata or audio; tests check this through every process.
- `GET /metrics` on the service ports needs an operator key; the probe port is off by default and listens on 127.0.0.1.

### Internal

- New migrations `0005_quotas`, `0006_job_trace`, `0007_audit_log`, `0008_webhook_routing` and `0009_worker_encoders`.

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
- Added retention: `expires_at` on files and jobs (a transcript's period shows as `request.expiry.transcript_days`; 0.3.0 adds `result.transcript_expires_at`), `RETENTION_*` defaults and caps, per-tenant periods, `ttl_seconds` on uploads and `retention.transcript_days` on transcriptions.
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

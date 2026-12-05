# Running the service

This guide is for the people who run Specivo Speech for others. It covers what to run, how to
configure it, and the routine tasks. The design behind it is in the
[architecture section](../architecture/index.md); what the operator must provide for security is
on [Security model](../security/index.md#what-the-operator-must-provide).

## What to run

| Process | Command | How many |
|---|---|---|
| API | `specivo-speech api` | One or more, behind TLS |
| Media worker | `specivo-speech daemon` with `WORKER_POOLS=media` | One per few cores |
| Inference worker | `specivo-speech daemon` with `WORKER_POOLS=inference` | One per GPU, or per few CPU cores |
| Realtime worker | `specivo-speech realtime` | Optional, for synchronous recognition |
| Housekeeper | `specivo-speech housekeeper` (added in 0.2.0): webhook delivery, retention and blob sweeps, tenant purges ([Retention and deletion](retention.md)) | One (a second one is safe) |
| PostgreSQL | Version 19 | One server, shared by all processes |
| Blob store | A directory every process mounts (one host), or an S3-compatible bucket | |

One daemon with the default `WORKER_POOLS=inference,media` runs both pools; the examples split
them so that ffmpeg never runs next to the models. Every process is the same command, run from
one of three images (`docker build --target api|cpu|cuda`); which image carries what, and how
to install natively, is on [Installation](installation.md).

## Configuration

Every setting comes from the process environment. `.env.example` in the repository lists them
with comments, and [Settings](settings.md) lists every one with its default. Whether a `.env` file reaches the containers depends
on the compose example (see [Deployment profiles](deployment-profiles.md#every-profile)); set at
least `POSTGRES_PASSWORD`. The processes refuse to start without a database password, and the
development password is accepted only with `ENVIRONMENT=development`.

| Group | Main settings |
|---|---|
| Database | `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `MIGRATE_ON_START` |
| Uploads | `MAX_UPLOAD_BYTES` (2 GB), `MAX_CONCURRENT_UPLOADS` (8), `MAX_CONCURRENT_UPLOADS_PER_TENANT`, `UPLOAD_MIN_BYTES_PER_SEC`, `UPLOAD_RATE_GRACE_SECS` |
| Blob store | `BLOB_STORE` (`local` or `s3`), `BLOB_LOCAL_DIR`, `S3_BUCKET`, `S3_ENDPOINT_URL`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `SCRATCH_DIR`, `BLOB_ORPHAN_GRACE_SECS` |
| Queue | `WORKER_POOLS`, `JOB_LEASE_SECS`, `JOB_HEARTBEAT_SECS`, `MAX_FILE_RETRIES`, `QUEUE_LISTEN`, `QUEUE_POLL_SECS`, `CLAIM_AFFINITY_MAX_SKIP_SECS`, `CLAIM_AFFINITY_WINDOW`, `WORKER_SHUTDOWN_GRACE_SECS` |
| Media | `MEDIA_SANDBOX`, `MEDIA_MAX_INPUT_BYTES`, `MEDIA_MAX_DURATION_SECS`, `MEDIA_TOOL_MEMORY_MB`, `MEDIA_THREADS` |
| Models and engines | `MODELS_DIR`, `MODELS_HOST_DIR` (compose), `MODELS_OVERLAY_DIR`, `MODELS_READ_ONLY`, `ROUTING_RULES`, `DEVICE`, `COMPUTE_TYPE`, `DIARIZE_DEVICE`, `WORKER_MEMORY_BUDGET_MB`, `WORKER_GPU_MEMORY_BUDGET_MB`, `WARM_MODELS`, `ALIGNERS_KEPT`, `MODEL_IDLE_UNLOAD_SECS` |
| Transcripts | `TRANSCRIPT_RENDERS_PER_TENANT`, `TRANSCRIPT_RENDER_CACHE_MB`, `TRANSCRIPT_RENDER_MAX_MB` |
| Languages | `LANGUAGE_UNCERTAIN_SHARE`, `LANGUAGE_MIXED_SHARE`, `LANGUAGE_MIN_RUN_MS`, `LANGUAGE_MIN_CONFIDENCE`, `LANGUAGE_ISLAND_MS`, `LANGUAGE_ISLAND_CONFIDENCE`, `MAX_LANGUAGES` (added in 0.2.0) |
| Webhooks | `SPEECH_SECRET_KEY`, `SPEECH_PREVIOUS_SECRET_KEYS`, `EGRESS_ALLOW_CIDRS`, `WEBHOOK_DELIVERY_ENABLED`, `WEBHOOK_TIMEOUT_SECS`, `WEBHOOK_RETRY_SCHEDULE`, `WEBHOOK_CONCURRENCY`, `WEBHOOK_MAX_ENDPOINTS_PER_TENANT`, `WEBHOOK_DISABLE_AFTER_DAYS`, `WEBHOOK_DELIVERIES_KEEP_DAYS` (added in 0.2.0) |
| Retention and the housekeeper | `RETENTION_SOURCE_HOURS`, `RETENTION_OUTPUT_DAYS`, `RETENTION_TRANSCRIPT_DAYS`, `RETENTION_JOB_DAYS`, `RETENTION_RECEIPT_DAYS` and their `_MAX_` caps, `HOUSEKEEPER_SWEEP_SECS`, `HOUSEKEEPER_SWEEP_BATCH`, `HOUSEKEEPER_SWEEP_MAX_SECS`, `BLOB_SWEEP_SECS` (added in 0.2.0) |
| Realtime | `REALTIME_MODELS`, `REALTIME_MEMORY_BUDGET_MB`, `REALTIME_GPU_MEMORY_BUDGET_MB`, `REALTIME_COMPUTE_TYPE`, `RECOGNIZE_MAX_SECONDS`, `RECOGNIZE_MAX_BYTES`, `RECOGNIZE_DEADLINE_SECONDS` |
| Reverse proxy | `ROOT_PATH`, `PROXY_HEADERS`, `FORWARDED_ALLOW_IPS` |

Secrets are never printed by the processes. Keys are not configured in `.env` at all: they are
made with the key command ([Tenants and keys](tenants-and-keys.md)).

## Database and migrations

With `MIGRATE_ON_START=true` (the default) every process migrates the schema when it starts,
serialised by an advisory lock, so a single-host deployment needs no separate step. For a
deployment shared by several tenants, migrate as a release step and run the services without
DDL rights:

```sh
specivo-speech migrate --status   # the current revision
specivo-speech migrate            # to the latest revision, with the schema owner's role
```

Then run the services with `MIGRATE_ON_START=false` and a database role that has only SELECT,
INSERT, UPDATE and DELETE. A process started against an old schema then refuses to start.

Set `idle_in_transaction_session_timeout` on the services' role (for example
`ALTER ROLE speech_service SET idle_in_transaction_session_timeout = '60s';`), so a stuck client
cannot hold row locks or block vacuum.

A direct connection and a transaction pooler (PgBouncer in transaction mode) both work. Behind a
transaction pooler set `QUEUE_LISTEN=false`, so the daemons poll for new jobs instead of waiting
for a notification.

## Behind a reverse proxy

Put TLS in front of the API and the realtime worker. Then:

- `ROOT_PATH` when the proxy serves the service under a prefix such as `/speech`.
- `FORWARDED_ALLOW_IPS` set to the proxy's address, so the client address is taken from
  `X-Forwarded-For` only when the request came through the proxy. The proxy must overwrite that
  header, not append to it; keys restricted to networks rely on it.
- The proxy's own limits: a body size of at least `MAX_UPLOAD_BYTES` plus 1 MiB, and body and
  read timeouts long enough for large uploads (in nginx: `client_max_body_size`,
  `client_body_timeout`, `proxy_read_timeout`).
- No CORS headers: the API is for servers. Add CORS at the proxy only if a browser client really
  needs it.

## Health and status

| Endpoint | Key | Answers |
|---|---|---|
| `GET /healthz` | None | The API process answers |
| `GET /readyz` | None | The database and the blob store answer; otherwise `503 not_ready`, without saying which |
| `GET /healthz` (realtime) | None | The realtime process answers |
| `GET /readyz` (realtime) | None | Every pinned model is loaded and warm, and the database answers (added in 0.2.0; replaces the deprecated `GET /api/v1/recognize/health`) |
| `GET /v1/admin/status` | `operator` scope | Database and blob store latency, open jobs per pool (queued, running, expired leases), and the live workers with their state, version and models |

`expired_leases` staying above zero means no daemon is running the lease sweep. Workers on an
older release than the API show it in `workers[].version`.

The images declare no Docker health check, because each image runs more than one kind of
process. Set the probe per service: `curl -fsS http://127.0.0.1:8000/healthz` for the API (as
every compose example does) and `/readyz` for the realtime worker (as the `cpu-server` example
does since 0.2.0). The daemons and the housekeeper have no HTTP port and no probe; each keeps a
heartbeat in its `workers` row, which `GET /v1/admin/status` shows (the housekeeper with
`kind: housekeeper`).

## Logs

The processes log to standard output. Lines carry ids, tenant ids, key prefixes, model ids,
sizes, durations and error codes, never audio, transcript text, file names or client metadata.
The API writes no access log unless started with `--access-log`, and that log drops query
strings. When a client reports a problem, ask for the `request_id` of the answer.

## What's next

- [Installation](installation.md)
- [Deployment profiles](deployment-profiles.md)
- [The data directory](data-directory.md)
- [The GPU machine](gpu-machine.md)
- [Hardening checklist](hardening.md)
- [Settings](settings.md)
- [Models](models.md)
- [Blob storage](blob-storage.md)
- [Retention and deletion](retention.md) (added in 0.2.0)
- [Tenants and keys](tenants-and-keys.md)
- [Production checklist](production.md)
- [Upgrading](../upgrading.md)

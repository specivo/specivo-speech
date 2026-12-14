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
| Housekeeper | `specivo-speech housekeeper` (added in 0.2.0): webhook delivery, retention and blob sweeps, tenant purges ([Retention and deletion](retention.md)), since 0.4.0 also fetches by URL ([Fetch by URL](fetch-by-url.md)) | One (a second one is safe) |
| Everything in one process | `specivo-speech local` (added in 0.4.0): instead of all of the above and PostgreSQL, for one person on one computer ([The local profile](local-profile.md)) | One per data directory |
| PostgreSQL | Version 19: your own server, or the bundled one of the compose examples, optionally behind PgBouncer ([The database](database.md)) | One server, shared by all processes |
| Blob store | A directory every process mounts (one host), or an S3-compatible bucket | |

One daemon with the default `WORKER_POOLS=inference,media` runs both pools; the examples split
them so that ffmpeg never runs next to the models. Inference workers on different hardware can each
have a pool of their own ([A GPU machine](gpu-machine.md#a-pool-of-its-own)). Every process is the same command, run from
one of three images (`docker build --target api|cpu|cuda`); which image carries what, and how
to install natively, is on [Installation](installation.md).

## Configuration

Every setting comes from the process environment. `.env.example` in the repository lists them
with comments, and [Settings](settings.md) lists every one with its default. Whether a `.env` file reaches the containers depends
on the compose example (see [Deployment profiles](deployment-profiles.md#every-profile)); set at
least `DATABASE_URL` and `DATABASE_PASSWORD`. The processes refuse to start without them, and the
development passwords are accepted only with `ENVIRONMENT=development`.

| Group | Main settings |
|---|---|
| Database | `DATABASE_URL`, `DATABASE_USER`, `DATABASE_PASSWORD`, `DATABASE_PASSWORD_FILE`, `MIGRATION_DATABASE_URL`, `DATABASE_POOLER`, `MIGRATE_ON_START` ([The database](database.md)) |
| Uploads | `MAX_UPLOAD_BYTES` (2 GB), `MAX_CONCURRENT_UPLOADS` (8), `MAX_CONCURRENT_UPLOADS_PER_TENANT`, `UPLOAD_MIN_BYTES_PER_SEC`, `UPLOAD_RATE_GRACE_SECS` |
| Connection pools | `API_DB_POOL_SIZE`, `API_DB_POOL_MAX_OVERFLOW`, `API_DB_POOL_TIMEOUT_SECS`, `REALTIME_DB_POOL_SIZE`, `REALTIME_DB_POOL_MAX_OVERFLOW`, `REALTIME_DB_POOL_TIMEOUT_SECS` (added in 0.3.0), `WORKER_DB_POOL_SIZE`, `WORKER_DB_POOL_MAX_OVERFLOW`, `WORKER_DB_POOL_TIMEOUT_SECS` |
| Database roles | `DB_ROLE_PREFIX`, `SPEECH_DB_PASSWORD_<ROLE>` (added in 0.3.0; [Database roles](../security/database-roles.md)) |
| Quotas and limits | `TENANT_REQUESTS_PER_MINUTE`, `TENANT_MAX_QUEUED_JOBS` (1000), `TENANT_MAX_QUEUED_AUDIO_HOURS`, `TENANT_MAX_RUNNING_JOBS`, `TENANT_AUDIO_HOURS_PER_DAY`, `TENANT_AUDIO_HOURS_PER_MONTH`, `TENANT_RECOGNIZE_SECONDS_PER_DAY`, `TENANT_STORAGE_GB`, `POOL_MAX_QUEUED_HOURS`, `QUEUE_FULL_RETRY_AFTER_SECS`, `ADMISSION_AUDIO_KBPS`, `AUTH_FAILURES_PER_MINUTE`, `AUTH_FAILURE_BURST` (added in 0.3.0; [Quotas and limits](quotas.md)) |
| Blob store | `BLOB_STORE` (`local` or `s3`), `BLOB_LOCAL_DIR`, `S3_BUCKET`, `S3_ENDPOINT_URL`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `SCRATCH_DIR` (one per media daemon, never shared) |
| Blob sweep | `BLOB_SWEEP_SECS`, `BLOB_ORPHAN_GRACE_SECS`, `BLOB_SWEEP_BATCH`, `BLOB_SWEEP_MAX_SECS` (housekeeper only) |
| Queue | `WORKER_POOLS`, `JOB_LEASE_SECS`, `JOB_HEARTBEAT_SECS`, `MAX_FILE_RETRIES`, `QUEUE_LISTEN`, `QUEUE_POLL_SECS`, `CLAIM_AFFINITY_MAX_SKIP_SECS`, `CLAIM_AFFINITY_WINDOW`, `WORKER_SHUTDOWN_GRACE_SECS`, `PRIORITY_AGING_MINUTES`, `CLAIM_TENANT_TURNS` (added in 0.3.0), `IDLE_EXIT_AFTER_SECS` (added in 0.3.0) |
| Media | `MEDIA_SANDBOX`, `MEDIA_MAX_INPUT_BYTES`, `MEDIA_MAX_DURATION_SECS`, `MEDIA_TOOL_MEMORY_MB`, `MEDIA_THREADS` |
| Models and engines | `MODELS_DIR`, `MODELS_HOST_DIR` (compose), `MODELS_OVERLAY_DIR`, `MODELS_READ_ONLY`, `ROUTING_RULES`, `INFERENCE_POOLS` (added in 0.4.0), `DEVICE`, `COMPUTE_TYPE`, `DIARIZE_DEVICE`, `WORKER_MEMORY_BUDGET_MB`, `WORKER_GPU_MEMORY_BUDGET_MB`, `WARM_MODELS`, `ALIGNERS_KEPT`, `MODEL_IDLE_UNLOAD_SECS` |
| Transcripts | `TRANSCRIPT_RENDERS_PER_TENANT`, `TRANSCRIPT_RENDER_CACHE_MB`, `TRANSCRIPT_RENDER_MAX_MB` |
| Languages | `LANGUAGE_UNCERTAIN_SHARE`, `LANGUAGE_MIXED_SHARE`, `LANGUAGE_MIN_RUN_MS`, `LANGUAGE_MIN_CONFIDENCE`, `LANGUAGE_ISLAND_MS`, `LANGUAGE_ISLAND_CONFIDENCE`, `MAX_LANGUAGES` (added in 0.2.0) |
| Webhooks | `SPEECH_SECRET_KEY`, `SPEECH_PREVIOUS_SECRET_KEYS`, `EGRESS_ALLOW_CIDRS`, `EGRESS_TENANT_DEFAULT`, `WEBHOOK_SENDS_PER_MINUTE`, `WEBHOOK_FILE_EXPIRING_HOURS` (added in 0.3.0), `WEBHOOK_DELIVERY_ENABLED`, `WEBHOOK_TIMEOUT_SECS`, `WEBHOOK_RETRY_SCHEDULE`, `WEBHOOK_CONCURRENCY`, `WEBHOOK_MAX_ENDPOINTS_PER_TENANT`, `WEBHOOK_DISABLE_AFTER_DAYS`, `WEBHOOK_DELIVERIES_KEEP_DAYS` (added in 0.2.0) |
| Fetch by URL | `URL_FETCH_ENABLED`, `URL_FETCH_PREFIXES`, `URL_FETCH_TENANT_DEFAULT`, `URL_FETCH_ALLOW_CIDRS`, `URL_FETCH_MAX_BYTES`, `URL_FETCH_TIMEOUT_SECS`, `URL_FETCH_MAX_ATTEMPTS`, `URL_FETCH_CONCURRENCY` (added in 0.4.0; [Fetch by URL](fetch-by-url.md)) |
| Remote engines | `REMOTE_ENGINES_ENABLED`, `REMOTE_ENGINES_ALLOW_CIDRS` (added in 0.4.0; [Remote engines](remote-engines.md)) |
| Retention and the housekeeper | `RETENTION_SOURCE_HOURS`, `RETENTION_OUTPUT_DAYS`, `RETENTION_TRANSCRIPT_DAYS`, `RETENTION_JOB_DAYS`, `RETENTION_RECEIPT_DAYS` and their `_MAX_` caps, `HOUSEKEEPER_SWEEP_SECS`, `HOUSEKEEPER_SWEEP_BATCH`, `HOUSEKEEPER_SWEEP_MAX_SECS` (added in 0.2.0), `RETENTION_USAGE_MONTHS` (added in 0.4.0) |
| Realtime | `REALTIME_MODELS`, `REALTIME_MEMORY_BUDGET_MB`, `REALTIME_GPU_MEMORY_BUDGET_MB`, `REALTIME_COMPUTE_TYPE`, `RECOGNIZE_MAX_SECONDS`, `RECOGNIZE_MAX_BYTES`, `RECOGNIZE_DEADLINE_SECONDS`, `RECOGNIZE_MAX_WAITING`, `REALTIME_SHARED_GATE` (added in 0.3.0) |
| Reverse proxy | `ROOT_PATH`, `PROXY_HEADERS`, `FORWARDED_ALLOW_IPS` |
| Logs, metrics and tracing | `LOG_FORMAT`, `LOG_LEVEL`, `METRICS_PORT`, `METRICS_HOST`, `METRICS_TENANT_LABEL`, `OTEL_ENABLED`, `OTEL_SERVICE_NAME` (added in 0.3.0; [Monitoring](monitoring.md)) |

Secrets are never printed by the processes. Keys are not configured in `.env` at all: they are
made with the key command ([Tenants and keys](tenants-and-keys.md)).

## Database and migrations

With `MIGRATE_ON_START=true` (the default) every process migrates the schema when it starts,
serialised by a transaction-level advisory lock, so a single-host deployment needs no separate step. For a
deployment shared by several tenants, migrate as a release step and run the services without
DDL rights:

```sh
specivo-speech migrate --status   # the current revision
specivo-speech migrate            # to the latest revision, with the schema owner's role
```

Then run the services with `MIGRATE_ON_START=false`, each with a role of its own. Since 0.3.0
`specivo-speech roles grant --create` makes those roles (`speech_api`, `speech_worker`,
`speech_media`, `speech_realtime`, `speech_housekeeper`) with only the rights each process needs,
and `migrate` grants again after an upgrade ([Database roles](../security/database-roles.md)).
A process started against an old schema refuses to start. `specivo-speech doctor` checks that
each process connects as its role with exactly its rights ([The doctor command](doctor.md)).

Times that are compared with stored times (file and key expiry, a key's last use, the wait for a
file in use, a purge's leftover check, the queue's ageing) are taken from the database's clock
(since 0.3.0), so a service host whose clock drifts does not shift them. The blob orphan sweep
still compares the process's clock with the blob store's modification times; its grace period
(`BLOB_ORPHAN_GRACE_SECS`) absorbs normal skew. Keep the hosts in NTP sync all the same.

Set `idle_in_transaction_session_timeout` on the services' roles (for example
`ALTER ROLE speech_api SET idle_in_transaction_session_timeout = '60s';`, and the same for the
other roles), so a stuck client cannot hold row locks or block vacuum. `doctor` warns when it is
off (`db_role_timeouts`).

The database can be your own PostgreSQL server or the bundled one of the compose examples, with
or without PgBouncer in front; a direct connection, a session pooler and a transaction pooler
all work. Behind a pooler set `DATABASE_POOLER` to its mode: in transaction mode the daemons poll
for new jobs instead of waiting for a notification, and migrations should take a direct route
(`MIGRATION_DATABASE_URL`). Topologies, TLS, PgBouncer's authentication and the connection
budget are on [The database](database.md).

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
| `GET /readyz` (realtime) | None | Every pinned model is loaded and warm, and the database answers (added in 0.2.0) |
| `GET /v1/admin/status` | `operator` scope | Database and blob store latency, open jobs per pool (queued, running, expired leases, and since 0.3.0 queued audio and the oldest wait), and the live workers with their state, version, models and encoders |
| `GET /v1/recognize/status` (realtime) | `operator` scope | Added in 0.3.0. Per pinned model: ready, waiting, busy, idle time, load error; the decode and body slots in use |
| `GET /metrics` | `operator` scope | Added in 0.3.0. The process's Prometheus metrics |

`expired_leases` staying above zero means no daemon is running the lease sweep. Workers on an
older release than the API show it in `workers[].version`.

The images declare no Docker health check, because each image runs more than one kind of
process. Set the probe per service: `curl -fsS http://127.0.0.1:8000/healthz` for the API (as
every compose example does) and `/readyz` for the realtime worker (as the `cpu-server` example
does since 0.2.0). Since 0.3.0 every process, the daemons and the housekeeper included, can serve
`/healthz`, `/readyz` and `/metrics` on a probe port of its own (`METRICS_PORT`, off by
default); the compose examples set `9400` and use it as the health check of the daemons, the
media worker and the housekeeper ([Monitoring](monitoring.md)). Each daemon and the housekeeper
also keeps a heartbeat in its `workers` row, which `GET /v1/admin/status` shows (the housekeeper
with `kind: housekeeper`).

## Logs

The processes log to standard error. Lines carry ids, tenant ids, key prefixes, model ids,
sizes, durations and error codes, never audio, transcript text, file names or client metadata.
The API writes no access log unless started with `--access-log`, and that log drops query
strings. When a client reports a problem, ask for the `request_id` of the answer: since 0.3.0
every log line of that request carries it, and `LOG_FORMAT=json` writes one JSON object per line.
A failure is logged as the error's type and a code, not its message
([Monitoring](monitoring.md#logs)).

Operator and security actions (keys, tenants, webhook endpoints, deletions through the API,
throttled key lookups, migrations, role grants) are kept apart from the logs, in the
[audit log](../security/audit-log.md) (added in 0.3.0): `specivo-speech audit list` or
`GET /v1/admin/audit-log`.

## What's next

- [Installation](installation.md)
- [The database](database.md)
- [Deployment profiles](deployment-profiles.md)
- [The data directory](data-directory.md)
- [The local profile](local-profile.md)
- [The GPU machine](gpu-machine.md)
- [Hardening checklist](hardening.md) and [the doctor command](doctor.md)
- [Monitoring](monitoring.md)
- [Quotas and limits](quotas.md)
- [Settings](settings.md)
- [Models](models.md)
- [Blob storage](blob-storage.md)
- [Retention and deletion](retention.md) (added in 0.2.0)
- [Fetch by URL](fetch-by-url.md) (added in 0.4.0)
- [Remote engines](remote-engines.md) (added in 0.4.0)
- [Tenants and keys](tenants-and-keys.md)
- [Production checklist](production.md)
- [Upgrading](../upgrading.md)

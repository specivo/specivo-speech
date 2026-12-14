# Settings

Every setting is an environment variable. Each process also reads a `.env` file in its working
directory when one is there ([the local profile](local-profile.md#settings): in its data directory). An empty variable counts as unset, so the default applies. A value
the process cannot accept (a bad pool name, a heartbeat longer than half the lease, a grace period
below its minimum, a number that is not a number) stops the process or command at start with
`specivo-speech: invalid settings` and one line per variable, and exit code 2. The message names
the variables and never shows a secret's value. Before 0.2.0 a value of the wrong type ended in a traceback
with exit code 1.

`.env.example` in the repository lists the settings with comments. This page lists them by
group, with their defaults. Each section names the processes that read it: the API
(`specivo-speech api`), the daemons (`specivo-speech daemon`, inference and media workers), the
housekeeper (`specivo-speech housekeeper`, added in 0.2.0), the realtime worker
(`specivo-speech realtime`) and the commands (`migrate`, `tenants`, `keys`, `models`).
[The local profile](local-profile.md#settings) (`specivo-speech local`) is all of these processes
in one; it sets some settings itself and has other defaults for a few.

## Secrets from files

Every secret setting has a variant with `_FILE` at the end that names a file to read the value
from (all but `DATABASE_PASSWORD_FILE` and `SPEECH_DB_PASSWORD_<ROLE>_FILE` added in 0.4.0):

| Setting | Read |
|---|---|
| `DATABASE_PASSWORD_FILE` | again for every new connection |
| `SPEECH_SECRET_KEY_FILE`, `SPEECH_PREVIOUS_SECRET_KEYS_FILE` | at start |
| `S3_ACCESS_KEY_ID_FILE`, `S3_SECRET_ACCESS_KEY_FILE` | at start |
| `SPEECH_DB_PASSWORD_API_FILE`, `SPEECH_DB_PASSWORD_WORKER_FILE`, `SPEECH_DB_PASSWORD_MEDIA_FILE`, `SPEECH_DB_PASSWORD_REALTIME_FILE`, `SPEECH_DB_PASSWORD_HOUSEKEEPER_FILE` | by `roles grant`, when it sets that role's password |
| `HF_TOKEN_FILE` | by `models install`, when it needs the token |

The rules are the same for all of them. The file wins over the variable without `_FILE`. A trailing
line break is dropped. The file must not be readable by others, nor writable by anyone but its
owner (mode `0400`, or `0440` for a group). A file that is missing, empty or open to others stops
the process (or the command that reads it), with a message that names the setting and never the
content.

With Docker Compose, put each secret in a file and hand it over with `secrets:`. Compose mounts
the file as it is on the host, with its owner and mode, so it must belong to the containers' user:

```sh
sudo install -d -m 0700 -o 10005 -g 10005 secrets
openssl rand -hex 32 | sudo install -m 0400 -o 10005 -g 10005 /dev/stdin secrets/api-db-password
openssl rand -hex 32 | sudo install -m 0400 -o 10005 -g 10005 /dev/stdin secrets/secret-key
```

```yaml
# compose.override.yml (add it to COMPOSE_FILE when you set that)
services:
  migrate:                       # gives the role its password
    environment:
      SPEECH_DB_PASSWORD_API_FILE: /run/secrets/api_db_password
    secrets: [api_db_password]
  api:                           # logs in with it
    environment:
      DATABASE_PASSWORD_FILE: /run/secrets/api_db_password
      SPEECH_SECRET_KEY_FILE: /run/secrets/secret_key
    secrets: [api_db_password, secret_key]
  housekeeper:
    environment:
      SPEECH_SECRET_KEY_FILE: /run/secrets/secret_key
    secrets: [secret_key]
secrets:
  api_db_password:
    file: ./secrets/api-db-password
  secret_key:
    file: ./secrets/secret-key
```

Other ways to hand the file over, and what each needs:

- **Kubernetes:** a secret volume's files are `0644` by default, which is refused. Set
  `defaultMode: 0400` on the volume and `fsGroup: 10005` in the pod's `securityContext`: the files
  then belong to root and that group with mode `0440`.
- **Swarm:** `docker secret` files are `0444` by default, which is refused. Use the long form with
  `uid: "10005"`, `gid: "10005"` and `mode: 0400`.
- **Compose secrets made from `environment:`** are `0444` too and take the same long form. Compose
  refuses them for a service with a read-only root, as the ones in the examples are: use `file:`
  there.
- **Docker Desktop on Windows:** a file on a Windows drive shows up as `0777` in the container,
  whatever you set, and is refused. Keep the secret files (and the compose directory) in the
  WSL 2 file system.

The other roles work the same way. The services are named `speech-migrate`, `speech-api` and so
on in `cpu-server`. Where a compose file insists on a variable (`SPEECH_DB_PASSWORD_API`), keep any
text in `.env`, for example `in-a-file`: the file wins. The bundled PostgreSQL takes the schema
owner's password from `DATABASE_PASSWORD` in `.env` on its first start; after that the variable can
hold a placeholder too, with `DATABASE_PASSWORD_FILE` on the migrate service.

`OTEL_EXPORTER_OTLP_HEADERS` is read by the OpenTelemetry library, which has no file variant.

## Which process reads what

A process checks the settings it reads, and stops with exit code 2 when one of them is invalid. A
value it does not read, valid or not, never stops it. So one `.env` can serve every service.

| Group | API | Daemons | Housekeeper | Realtime worker | Commands |
|---|---|---|---|---|---|
| [Database](#database) | yes | yes | yes | yes | all but `models` |
| [Connection pools](#connection-pools) | `API_DB_POOL_*` | `WORKER_DB_POOL_*` | `WORKER_DB_POOL_*` | `REALTIME_DB_POOL_*` | `WORKER_DB_POOL_*` |
| [API](#api) | yes | `MODELS_OVERLAY_DIR` | `INFERENCE_POOLS` | `MODELS_OVERLAY_DIR` | `models`: `MODELS_OVERLAY_DIR` |
| [Behind a reverse proxy](#behind-a-reverse-proxy) | yes | | | yes | |
| [Quotas and limits](#quotas-and-limits) | yes | `TENANT_MAX_RUNNING_JOBS`, `TENANT_MAX_QUEUED_AUDIO_HOURS`, `TENANT_AUDIO_HOURS_*`, `TENANT_STORAGE_GB` | yes | `TENANT_REQUESTS_PER_MINUTE`, `TENANT_RECOGNIZE_SECONDS_PER_DAY`, `AUTH_FAILURE*` | |
| [Blob store](#blob-store) | yes | yes | yes | | |
| [Blob sweep](#blob-sweep) | | | yes | | |
| [Job queue](#job-queue) | | yes | | | |
| [Media](#media) | | media pool | | `MEDIA_SANDBOX` | |
| [Models and engines](#models-and-engines) | | inference pool | | yes | `models` |
| [Webhooks](#webhooks) | the secret key, the egress rules, `WEBHOOKS_ENABLED` and the per-tenant limits | | the secret key, the egress rules and delivery | | `tenants set --egress-allow`: `EGRESS_ALLOW_CIDRS` |
| [Fetch by URL](#fetch-by-url) | yes | | yes | | `tenants set --url-fetch-prefixes`: `URL_FETCH_PREFIXES`, `URL_FETCH_ALLOW_HTTP_LOOPBACK` |
| [Remote engines](#remote-engines) | yes | inference pool | | | `remote` |
| [Retention](#retention) | yes | | yes | | `tenants set` |
| [Housekeeper](#housekeeper) | | | yes | | |
| [Realtime worker](#realtime-worker) | | | | yes | |
| [Logs, metrics and tracing](#logs-metrics-and-tracing) | yes | yes | yes | yes | |

The log, metrics and tracing settings (`LOG_FORMAT`, `LOG_LEVEL`, `METRICS_*`, `OTEL_*`) are
read by every process. `WORKER_DB_POOL_*` belongs to the database settings, so the API and the
realtime worker check it as well. The tenant quotas' defaults are read by the API, and those for
API keys and `/v1/recognize` by the realtime worker too; the daemons read the running limit and the
batch audio and storage quotas among them (the media worker checks a file's audio and the room for
its outputs once it is probed).

## Database

Read by every process and command except `models`. Topologies, TLS, poolers and PgBouncer are
on [The database](database.md).

| Setting | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | unset | Required. Where the database is: `postgresql://HOST[:PORT]/DATABASE[?libpq parameters]` (`postgres://` and `postgresql+psycopg://` are accepted too). No credentials: a user or password in the URL, or `user`, `password`, `sslpassword`, `passfile` or `service` in the query, is refused. Query keys must be libpq names (lower-case letters and `_`) and go to libpq unchanged (`sslmode`, `sslrootcert`, `host=` for a socket or several hosts, ...) |
| `DATABASE_USER` | unset | The role to connect as. Unset: libpq's default (`PGUSER`, else the account's name) |
| `DATABASE_PASSWORD` | empty | Required (or `DATABASE_PASSWORD_FILE`). Any character works. Unset, empty or a development password (`devpassword`, `dev-<role>-password`) stops the process unless `ENVIRONMENT=development` |
| `DATABASE_PASSWORD_FILE` | unset | A file holding the password, read again for every new connection; wins over `DATABASE_PASSWORD`. It must not be readable by others, nor writable by anyone but its owner (e.g. mode `0400`, or `0440` for a group) |
| `MIGRATION_DATABASE_URL` | unset (`DATABASE_URL`) | Where `migrate`, `MIGRATE_ON_START`, `roles` and the grants after a migration connect. Same rules as `DATABASE_URL`. Point it straight at PostgreSQL when `DATABASE_URL` goes through a pooler |
| `DATABASE_POOLER` | `none` | What sits in front of PostgreSQL: `none`, `session` or `transaction`. With `transaction` the daemons poll for new jobs instead of LISTEN (see `QUEUE_LISTEN`) |
| `PGSSLMODE`, `PGSSLROOTCERT`, `PGSSLKEY` | unset | libpq's own defaults, used where `DATABASE_URL` does not set `sslmode`, `sslrootcert` or `sslkey`. `doctor` reads them to judge the TLS a connection gets |
| `ENVIRONMENT` | `production` | `development` accepts the development passwords. Use it only for the local stack and tests |
| `MIGRATE_ON_START` | `true` | Migrate the schema at start, under a transaction-level advisory lock. With `false` a process refuses to start unless the schema is current. See [Database and migrations](index.md#database-and-migrations). A process that connects as its own role (below) needs `false` |
| `DB_ROLE_PREFIX` (added in 0.3.0) | `speech_` | Names of the process roles (`speech_api`, `speech_worker`, `speech_media`, `speech_realtime`, `speech_housekeeper`). Lower-case letters, digits and `_`. See [Database roles](../security/database-roles.md) |
| `SPEECH_DB_PASSWORD_<ROLE>`, `SPEECH_DB_PASSWORD_<ROLE>_FILE` (added in 0.3.0) | unset | Read only by `specivo-speech roles grant`: the password it gives role `<ROLE>` (`API`, `WORKER`, `MEDIA`, `REALTIME`, `HOUSEKEEPER`) when it creates it, or with `--rotate`. The [file](#secrets-from-files) wins |

### Connection pools

Every process keeps a pool: the size stays open, up to the overflow more open under load. In the
API and the realtime worker a request that finds no free connection within the wait answers
`503 busy` with `Retry-After: 5`; in the daemons, the housekeeper and the commands the operation
fails with an error. Every process's size plus overflow counts against the server's
`max_connections`, or the pooler's client limit
([The database](database.md#connection-budget)). A value out of range stops the process at start.

| Setting | Default | Meaning |
|---|---|---|
| `API_DB_POOL_SIZE` | `10` | Connections the API process keeps open (1 to 200) |
| `API_DB_POOL_MAX_OVERFLOW` | `20` | More connections it may open under load (0 to 400) |
| `API_DB_POOL_TIMEOUT_SECS` | `10` | Seconds a request waits for a free connection (above 0, at most 120) |
| `REALTIME_DB_POOL_SIZE` | `2` | The same for the realtime worker (key lookups and usage records) |
| `REALTIME_DB_POOL_MAX_OVERFLOW` | `4` | |
| `REALTIME_DB_POOL_TIMEOUT_SECS` | `3` | Must be shorter than `RECOGNIZE_DEADLINE_SECONDS` |
| `WORKER_DB_POOL_SIZE` | `2` | The same for each batch daemon, media worker, the housekeeper and the commands |
| `WORKER_DB_POOL_MAX_OVERFLOW` | `4` | |
| `WORKER_DB_POOL_TIMEOUT_SECS` | `10` | |

## API

| Setting | Default | Meaning |
|---|---|---|
| `MAX_UPLOAD_BYTES` | `2147483648` (2 GiB) | Largest upload. A body above this plus 1 MiB gets 413 before it is read |
| `MAX_CONCURRENT_UPLOADS` | `8` | Uploads one API process receives at once (1 to 1000). One more gets 503 with `Retry-After: 5` at once |
| `MAX_CONCURRENT_UPLOADS_PER_TENANT` | `0` | Uploads per tenant per process. `0` means half of `MAX_CONCURRENT_UPLOADS`, at least 1. One more gets 503 `busy` |
| `UPLOAD_MIN_BYTES_PER_SEC` | `16384` | After the grace period, a body slower than this on average gets 408 `request_timeout`. `0` turns the check off |
| `UPLOAD_RATE_GRACE_SECS` | `30` | Seconds before the rate check starts |
| `BLOB_IO_THREADS` | `16` | Threads for blob store calls (1 to 256). Keep it above `MAX_CONCURRENT_UPLOADS` |
| `TRANSCRIPT_RENDERS_PER_TENANT` | `2` | Transcript views and exports one tenant may have rendering at once, per process. The process-wide limit is a quarter of `BLOB_IO_THREADS` |
| `TRANSCRIPT_RENDER_CACHE_MB` | `64` | Memory cache of rendered views and exports. `0` turns it off |
| `TRANSCRIPT_RENDER_MAX_MB` | `64` | Largest transcript (uncompressed JSON) a view or export is rendered from. Above it: 413 `too_large`. The whole JSON document is always served. Since 0.4.0 also the largest an edit re-times (`retime_transcript_id`) when it is below that limit of its own, 32 MB |
| `IDEMPOTENCY_TTL_SECS` | `86400` | How long an `Idempotency-Key` is remembered |
| `IDEMPOTENCY_LOCK_SECS` | `90` | How long a request in progress holds its key without a renewal |
| `IDEMPOTENCY_LOCK_RENEW_SECS` | `30` | How often the hold is renewed while an upload streams (at most half the lock) |
| `LIST_SCAN_BUDGET` | `1000` | Rows one list request reads at most. With a filter, a page can be short or empty and still have a `next_cursor` |
| `API_DOCS_ENABLED` | `true` | Serve `GET /v1/openapi.json` (no key needed). `false` answers 404 there |
| `MAX_FILE_RETRIES` | `2` | A job gets 1 + this many attempts |
| `ROUTING_RULES` | empty | The deployment's routing rules. See [Models](models.md#choosing-models-routing-rules) |
| `INFERENCE_POOLS` | `inference` | Added in 0.4.0. Read by the API and the housekeeper. The inference pools jobs are planned for, comma-separated, in order of preference; each is a pool of a daemon's `WORKER_POOLS`. `name:on_demand` marks a pool whose machine is started when work waits: without a live worker its jobs are planned on its last worker's models, and wait. Without the flag such a pool is never chosen, and a request only it could run gets 503 `not_ready`: remove a pool that is gone for good. Names as in `WORKER_POOLS`; `media`, `conversion`, `edit`, `transcription`, `realtime`, `housekeeper` and `local` are reserved. The API refuses to start with a wrong name, a name given twice or an unknown flag. See [A pool of its own](gpu-machine.md#a-pool-of-its-own) |
| `MODELS_OVERLAY_DIR` | empty | The catalogue overlay, read by the API, the workers and `models`. See [Models](models.md#adding-or-changing-models-the-overlay) |

The API's `--access-log` flag turns on a request log without query strings. The default is off.

## Behind a reverse proxy

Read by the API and the realtime worker. The flags `--root-path`, `--proxy-headers` /
`--no-proxy-headers` and `--forwarded-allow-ips` of both commands override them.

| Setting | Default | Meaning |
|---|---|---|
| `ROOT_PATH` | empty | Path prefix the proxy serves the server under, for example `/speech` |
| `PROXY_HEADERS` | `true` | Trust `X-Forwarded-For` and `X-Forwarded-Proto` from `FORWARDED_ALLOW_IPS` |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Comma-separated proxy addresses or networks. `*` trusts every peer: only safe when nothing but the proxy reaches the server and the proxy overwrites `X-Forwarded-For`. The client address also keys the throttle of failed keys (`AUTH_FAILURES_PER_MINUTE`): when the proxy is not listed here every client shares the proxy's address and one bucket; when the header can be forged a client can pick another's address |

## Quotas and limits

Added in 0.3.0. The deployment's defaults of the tenant quotas, the queue ceiling of a pool and
the throttle of failed key lookups. A tenant's own quota (`specivo-speech tenants set NAME
--quota name=value`) wins over the default, also when it is higher. `0` means no limit. Every
limit is 0 to 10^9. [Quotas and limits](quotas.md) explains how they work together; clients see
them as described in [Rate limits and quotas](../integrators/limits.md).

Read by the API. The realtime worker reads `TENANT_REQUESTS_PER_MINUTE`,
`TENANT_RECOGNIZE_SECONDS_PER_DAY`, `AUTH_FAILURES_PER_MINUTE` and `AUTH_FAILURE_BURST`: give it the
API's values. The daemons read `TENANT_MAX_RUNNING_JOBS` (the claim),
`TENANT_MAX_QUEUED_AUDIO_HOURS`, `TENANT_AUDIO_HOURS_PER_DAY` / `_PER_MONTH` and `TENANT_STORAGE_GB` (the media worker checks them
again once its probe knows a transcription's length, or the size of a conversion's outputs): give
those the same values on the API and the daemons.

| Setting | Default | Meaning |
|---|---|---|
| `TENANT_REQUESTS_PER_MINUTE` | `0` | Requests of one tenant (all its keys together) per minute, per API or realtime process. Quota `requests_per_minute` |
| `TENANT_MAX_QUEUED_JOBS` | `1000` | Queued jobs of one tenant. One more is refused with 429 `queue_full`. Quota `max_queued_jobs` |
| `TENANT_MAX_QUEUED_AUDIO_HOURS` | `0` | Audio of one tenant's queued jobs. Quota `max_queued_audio_hours` |
| `TENANT_MAX_RUNNING_JOBS` | `0` | Daemons (and the API, for `GET /v1/quotas`). Running jobs of one tenant in one pool; the claim skips a tenant at its limit. Soft: claims at the same moment may pass it. 0 to 100000. Quota `max_running_jobs` |
| `TENANT_AUDIO_HOURS_PER_DAY` | `0` | Batch audio of one tenant per UTC day: what ran plus what is queued or running. Quota `audio_hours_per_day` |
| `TENANT_AUDIO_HOURS_PER_MONTH` | `0` | The same per UTC calendar month. Quota `audio_hours_per_month` |
| `TENANT_RECOGNIZE_SECONDS_PER_DAY` | `0` | Realtime worker. Audio of `POST /v1/recognize` per UTC day, calls in flight included. Quota `recognize_seconds_per_day` |
| `TENANT_STORAGE_GB` | `0` | Stored files of one tenant in GB (10^9 bytes): uploads, conversion and edit outputs, and the expected outputs of open conversions and edits, not the internal recognition copies. Quota `storage_gb` |
| `POOL_MAX_QUEUED_HOURS` | `0` | Queued audio of every tenant together in one pool (a transcription counts against `media` and the inference pool it is planned for). A job that would pass it gets 429 `queue_full` when its tenant already has its [fair share](quotas.md#the-pool-ceiling-and-fair-shares) queued. Soft across tenants |
| `QUEUE_FULL_RETRY_AFTER_SECS` | `60` | `Retry-After` of a 429 `queue_full` for a tenant that finished fewer than two jobs in the last hour (1 to 3600); otherwise it follows [the tenant's own pace](quotas.md#retry-after-of-queue_full) |
| `ADMISSION_AUDIO_KBPS` | `128` | Bit rate an input counts at for the audio limits until the media worker has probed it (8 to 10000). A WAV, AIFF or FLAC file counts with the length in its header instead |
| `AUTH_FAILURES_PER_MINUTE` | `30` | Failed lookups of `ssk_` keys per client address and key prefix, per minute and process, before 429 `rate_limited`. Counted before the database is asked. `0` turns the throttle off |
| `AUTH_FAILURE_BURST` | `10` | Failed lookups allowed at once before the per-minute rate applies (1 to 100000) |

A tenant's `max_priority` quota (default 5, set with `tenants set NAME --max-priority N`) caps the
priority its jobs may ask for; it has no deployment setting. The rate limits and the throttle are
token buckets in each process's memory: with several API replicas a client gets up to replicas ×
the limit ([what to do about it](quotas.md#request-rate-limits)). Behind a
reverse proxy, list the proxy in [`FORWARDED_ALLOW_IPS`](#behind-a-reverse-proxy),
or every client shares the proxy's address in the throttle.

## Blob store

Read by the API, the daemons and the housekeeper. See [Blob storage](blob-storage.md).

| Setting | Default | Meaning |
|---|---|---|
| `BLOB_STORE` | `local` | `local` (a directory) or `s3` |
| `BLOB_LOCAL_DIR` | `/data/blobs` | Root of the local store. Every process must see the same directory |
| `SCRATCH_DIR` | empty | Where daemons copy blobs to work on them. Empty means `specivo-speech-scratch` in the system's temporary directory |
| `TMPDIR` | the system's | Where the API spools an upload while it arrives ([Uploads](blob-storage.md#uploads)). When it is set, the API does not start unless it is a directory it may write to. The compose examples set `/data/scratch` |
| `S3_BUCKET` | empty | Required with `s3`. The bucket must exist |
| `S3_ENDPOINT_URL` | empty | URL of an S3-compatible server. Empty means AWS |
| `S3_REGION` | `us-east-1` | Region |
| `S3_ADDRESSING_STYLE` | `path` | `path` (`https://host/bucket/key`, most self-hosted servers) or `virtual` (`https://bucket.host/key`) |
| `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | empty | Set both or neither. Empty uses boto3's own chain (`AWS_*` variables, shared files, an instance role) |
| `S3_ACCESS_KEY_ID_FILE`, `S3_SECRET_ACCESS_KEY_FILE` (added in 0.4.0) | unset | [Files](#secrets-from-files) that hold them |
| `S3_KEY_PREFIX` | empty | Puts every key under a prefix such as `speech/`. Must end with `/` |
| `S3_PART_SIZE_MB` | `16` | Multipart part size (5 to 512) |
| `S3_CA_BUNDLE` | empty | CA file for an endpoint signed by a private certificate authority |

### Blob sweep

Read by the housekeeper only, which runs the orphan sweep (since 0.2.0; the daemons ran it
before). Since 0.3.0 the API and the daemons no longer check these values either.

| Setting | Default | Meaning |
|---|---|---|
| `BLOB_SWEEP_SECS` | `3600` | How often the orphan sweep runs. `0` turns it off |
| `BLOB_ORPHAN_GRACE_SECS` | `86400` | Age before a blob without a row is deleted. At least 3600 |
| `BLOB_SWEEP_BATCH` | `1000` | Blobs, file rows, transcript rows and unfinished writes checked per run (1 to 100000) |
| `BLOB_SWEEP_MAX_SECS` | `300` | Longest sweep run |

## Job queue

Read by the daemons. [The queue](../architecture/queue.md) explains leases, hand-backs and
recovery.

| Setting | Default | Meaning |
|---|---|---|
| `WORKER_POOLS` | `inference,media` | Pools this daemon claims from. `media` runs ffmpeg; every other pool, such as `inference`, loads models and must be one of the API's `INFERENCE_POOLS`. The compose examples set it: `DAEMON_WORKER_POOLS` in `.env` for the inference daemon. Names: `a-z`, `0-9`, `_`, starting with a letter, at most 40 characters |
| `JOB_LEASE_SECS` | `90` | How long a claim holds without a heartbeat |
| `JOB_HEARTBEAT_SECS` | `30` | How often the lease is extended. At most half the lease |
| `JOB_SWEEP_SECS` | `15` | How often each daemon returns jobs with expired leases to the queue |
| `MAX_LEASE_LOSSES` | `3` | Lease losses before a job fails with `worker_crashed` |
| `WORKER_SHUTDOWN_GRACE_SECS` | `30` | On SIGTERM, how long a running job may go on before it is handed back |
| `WORKER_FINISH_GRACE_SECS` | `10` | Extra time for a job that is already storing its result |
| `WORKER_ROWS_KEEP_DAYS` | `7` | Rows of workers not seen this long are deleted, except the newest of each inference pool, which tells the API the models of a pool started on demand |
| `QUEUE_LISTEN` | unset | Wake on PostgreSQL notifications (LISTEN, on a connection of its own). Unset: on, unless `DATABASE_POOLER=transaction`. `true` with `DATABASE_POOLER=transaction` stops the daemon at start: LISTEN needs a session |
| `QUEUE_POLL_SECS` | `5` | Polling interval, used in any case as a fallback |
| `CLAIM_AFFINITY_MAX_SKIP_SECS` | `120` | Added in 0.2.0. Affinity: within the best priority, an inference worker takes a job whose models it has loaded before an older one that needs others, but never once the pool's oldest claimable job has waited this long. `0` turns affinity off |
| `CLAIM_AFFINITY_WINDOW` | `32` | Added in 0.2.0. How many of the best claimable jobs an affinity claim looks at, 1 to 1000 |
| `RETRY_BACKOFF_SECS` | `60` | Wait before retrying a failed attempt, doubled per earlier failure |
| `RETRY_BACKOFF_MAX_SECS` | `1800` | Longest wait |
| `RETRY_BACKOFF_JITTER` | `0.2` | A random share (0 to 1) taken off each wait |
| `PRIORITY_AGING_MINUTES` | `30` | Added in 0.3.0. A claimable job's priority counts one higher for every this many minutes it has waited, up to 9. `0` turns ageing off (0 to 10000) |
| `CLAIM_TENANT_TURNS` | `8` | Added in 0.3.0. Media pool only: a worker remembers the last this many tenants it served and lets another tenant's job of the same effective priority go first, so tenants take turns. `0` keeps strict queue order (0 to 64) |
| `TENANT_MAX_RUNNING_JOBS` | `0` | Added in 0.3.0. See [Quotas and limits](#quotas-and-limits) |

Keep the container's stop grace period above `WORKER_SHUTDOWN_GRACE_SECS` plus
`WORKER_FINISH_GRACE_SECS` plus about 10 s. The compose examples use 50 s.

## Media

Read by daemons with the `media` pool. `MEDIA_SANDBOX` is also read by the realtime worker. See
[The media sandbox](../security/media-sandbox.md). The same limits apply to the prepare stage of
a transcription and to [conversion jobs](../integrators/conversions.md) (added in 0.2.0): each
output of a conversion, and its decode check, gets the time and CPU limits of a conversion; its
size is capped at the format's largest size for the file's time budget, and all outputs of a job
share `MEDIA_MAX_OUTPUT_BYTES` and twice one output's time. The same holds for an edit with one output
per channel (added in 0.4.0).

| Setting | Default | Meaning |
|---|---|---|
| `MEDIA_SANDBOX` | `required` on Linux, `off` elsewhere | `required`: the tools run under Landlock, and the process does not start without Landlock ABI 4 (Linux 6.7). `best_effort`: Landlock when available, otherwise a warning. `off`: limits only (development) |
| `MEDIA_MAX_INPUT_BYTES` | `2147483648` | Largest file processed (`file_too_large` above it) |
| `MEDIA_MAX_DURATION_SECS` | `21600` (6 h) | Longest recording (`duration_too_long`) |
| `MEDIA_MAX_STREAMS` | `16` | Most streams in a file (`too_many_streams`) |
| `MEDIA_PROBE_TIMEOUT_SECS` | `30` | Wall-clock limit of a probe |
| `MEDIA_TOOL_TIMEOUT_SECS` | `60` | Base wall-clock limit of a conversion, and its floor |
| `MEDIA_TOOL_TIMEOUT_FACTOR` | `0.5` | Extra seconds per second of media |
| `MEDIA_TOOL_MEMORY_MB` | `1024` | Address space of one tool run (Linux). `0` leaves only the container's limit. The silence of one gap in a recording is held in it: at 1024 a single gap of one hour fits in a transcription and one of 10 minutes in a stereo edit or conversion. A longer one may fail with `media_limit_exceeded`, depending on the file's format |
| `MEDIA_THREADS` | `2` | ffmpeg threads per conversion |
| `MEDIA_MIN_BITRATE_KBPS` | `16` | Lowest bit rate of a real recording. A conversion or an edit never gets more time, or writes more audio, than the file's size could hold at this rate, and fails with `media_check_failed` when the recording goes on; a transcription never gets more silence written into its gaps. MP3 has a lower bound of its own, 8 kbit/s; so have Opus, AMR and GSM, 0.2 kbit/s when the file states its length and 2 kbit/s when it does not (per channel above two channels). A setting below those holds for them too |
| `MEDIA_MAX_OUTPUT_BYTES` | `4294967296` (4 GiB) | Added in 0.2.0. All outputs of one conversion job together; more fails the job with `media_limit_exceeded`. A 6-hour stereo archive copy needs about 3 GB; raise it for long multi-channel archives. For an [edit job](../integrators/edits.md), the raw PCM the edit works on: 16-bit at the output's rate and channels (32-bit for `archive`), sized from the time budget. A 6-hour stereo edit to `playback` needs about 4.2 GB, to `archive` at 48 kHz about 8.3 GB; the scratch disk needs that much free too |

## Models and engines

Read by the inference daemons and the realtime worker, except the rows marked "daemon only".
`MODELS_DIR`, `DEVICE` and the hub settings are also read by `models`, where `DEVICE` is the
default of `--device`. See [Models](models.md).

| Setting | Default | Meaning |
|---|---|---|
| `MODELS_DIR` | `/models` in the images; natively `$XDG_DATA_HOME/specivo-speech/models`, else `~/.local/share/specivo-speech/models` | The models directory. In containers choose the host directory with `MODELS_HOST_DIR` instead |
| `MODELS_HOST_DIR` | `./models` | Compose only: the host directory mounted at `/models`, relative to the compose file |
| `MODELS_READ_ONLY` | `true` | Workers only read the directory and never download. `models install` ignores it |
| `HF_TOKEN` | empty | Model hub token. Only for `models install` of a gated model; give it to that one command, never to the services |
| `HF_TOKEN_FILE` (added in 0.4.0) | unset | A [file](#secrets-from-files) that holds the token |
| `HF_ENDPOINT` | `https://huggingface.co` | Hub `models install` downloads from (a mirror with the same layout). Must be `https`, except for localhost |
| `DEVICE` | `cuda` (daemon), `cpu` (realtime) | `cpu`, `cuda` or `mps`. The `cpu` and `cuda` images set it to their own device; `.env.example` leaves it unset so that one `.env` serves both. The compose examples set it per service |
| `COMPUTE_TYPE` | `float16` (`int8` in the `cpu` image) | Daemon only. Quantization of CTranslate2 models. The realtime worker reads `REALTIME_COMPUTE_TYPE` instead |
| `DIARIZE_DEVICE` | empty | Daemon only. Run diarization on another device. Empty means `DEVICE` |
| `WORKER_MEMORY_BUDGET_MB` | `0` | Daemon only. Added in 0.2.0. Memory in MB the loaded models on the CPU or Apple MPS may take: each loaded model's catalogue `memory_mb`, plus the largest `decode_mb` among the running job's models. `0` means 75 % of the smallest memory limit of the process's cgroup and its parents (a container's limit, or since 0.3.0 a systemd unit's `MemoryMax=`), or of the machine's memory when there is none. See [Memory budget and warm models](models.md#memory-budget-and-warm-models) |
| `WORKER_GPU_MEMORY_BUDGET_MB` | `0` | Daemon only. Added in 0.2.0. The same for models on a CUDA card. `0` means 90 % of the card's memory |
| `WARM_MODELS` | empty | Daemon only. Added in 0.2.0. Catalogue ids, comma-separated, loaded at start and never unloaded. One that is unknown, cannot load on this worker or is larger than the budget stops the daemon at start (exit code 2) |
| `ALIGNERS_KEPT` | `2` | Daemon only. Added in 0.2.0. Aligners (one per language) kept loaded at most, 1 to 16. Loading one more unloads another aligner first |
| `IDLE_EXIT_AFTER_SECS` | `0` | Daemon only. Added in 0.3.0. Exit after this many seconds without a job, counted from the start and from the end of each job; `0` never exits. The service never powers a host off: a host unit reacts to the exit ([The GPU machine](gpu-machine.md#idle-exit)) |
| `IDLE_EXIT_CODE` | `0` | Daemon only. The exit code of that idle exit only: `0`, or 3 to 124 (1 and 2 are refused, and 125 and up). The GPU profiles set `99` when this is unset. A stop signal, a redeploy or a failure never exits with it |
| `MODEL_IDLE_UNLOAD_SECS` | `0` | Daemon only. When the worker finds no job, unload each model not used for this long; warm models stay. `0` keeps them loaded. Changed in 0.2.0: counted per model, no longer from the worker's last job |
| `WHISPER_THREADS` | `8` | CPU threads of faster-whisper. Keep it at most the container's CPUs (the `cpu-server` example sets `2` on the realtime worker and the daemon): more threads than CPUs make Whisper slower |
| `WHISPER_BATCH_SIZE` | `16` | Chunks Whisper decodes at once. This is the memory peak: a CPU decode needs about 0.5 GB (whisper-small) to 0.65 GB (large) per chunk of the batch, and the model pool reserves it in proportion (the catalogue's `decode_mb` is for 16). It is also the most a job decodes at once, so a decode never needs more than the pool reserved. When a decode runs out of memory, the retry halves the batch in use (with a batch of 4: 4, then 2, then 1); after the last try the job fails or is retried as usual. Lower it when memory runs out; a CPU gains no speed from more than a few |
| `TORCH_NUM_THREADS` | empty | Torch threads of the whole process (intra-op and inter-op), applied when the daemon or the realtime worker starts, before any model loads: GigaAM, the aligners and pyannote all obey it. Set it to the container's `cpus`. Empty or `0`: torch's default (the host's cores, not the container's allowance) for every model. Changed in 0.2.0: before, only GigaAM obeyed it. Changed in 0.3.0: GigaAM no longer sets 2 threads for the whole process when it loads and this is empty |
| `GIGAAM_BATCH_SIZE` | empty | GigaAM batch size, and the most it decodes at once. Empty leaves the engine's default (4); 1 to 256 (since 0.3.0 a value outside is refused at start). Running out of memory halves the batch in use for the retry, down to 1. The catalogue's `decode_mb` of GigaAM is for a batch of 4; since 0.3.0 the daemon's model pool counts it in proportion for a larger batch (8: twice) and unchanged for a smaller one |
| `VAD_THRESHOLD` | `0.5` | Speech probability a frame needs |
| `VAD_MIN_SPEECH_MS` | `250` | Shortest speech kept |
| `VAD_MIN_SILENCE_MS` | `500` | Shortest pause that ends speech |
| `VAD_SPEECH_PAD_MS` | `400` | Padding added to both sides of each stretch of speech |
| `LANGUAGE_UNCERTAIN_SHARE` | `0.6` | Daemon only. Added in 0.2.0. Whole-file detection: a winner under this share warns `language_uncertain` |
| `LANGUAGE_MIXED_SHARE` | `0.3` | Daemon only. Added in 0.2.0. Whole-file detection: two languages above this share each warn `mixed_language_suspected` |
| `LANGUAGE_MIN_RUN_MS` | `3000` | Daemon only. Added in 0.2.0. Per-chunk detection: a shorter chunk takes the language of its longer neighbour |
| `LANGUAGE_MIN_CONFIDENCE` | `0.5` | Daemon only. Added in 0.2.0. Per-chunk detection: a chunk identified with less confidence takes the language of its longer neighbour |
| `LANGUAGE_ISLAND_MS` | `5000` | Daemon only. Added in 0.2.0. Per-chunk detection: a single chunk between two runs of another language keeps its own only when longer than this ... |
| `LANGUAGE_ISLAND_CONFIDENCE` | `0.8` | Daemon only. Added in 0.2.0. ... and surer than this |
| `MAX_LANGUAGES` | `3` | Daemon only. Added in 0.2.0. Most languages one file is routed to (1 to 5); the smallest beyond it are merged into their neighbours with `languages_merged` |

The inference workers and the realtime worker point every library cache into `MODELS_DIR` and
turn off the libraries' telemetry: they set `PYANNOTE_METRICS_ENABLED=false` and
`HF_HUB_DISABLE_TELEMETRY=1` unless you set them yourself.

## Webhooks

Added in 0.2.0. Read by the API (it seals a new endpoint's signing secret, checks a URL at
registration and limits each tenant) and the housekeeper (it checks the URL again and delivers).
Give both the same secret keys and egress rules. The daemons send no webhooks and seal nothing:
they neither read nor check these settings; an inference daemon reads `SPEECH_SECRET_KEY` and
`SPEECH_PREVIOUS_SECRET_KEYS` only when a job runs on a [remote engine](remote-engines.md), to
open the vendor credential. The realtime worker reads none of them. Give the secret keys to the API and the housekeeper, and to
the inference daemons only when remote engines are on. The "Read by" column names the processes. See [Webhooks](../integrators/webhooks.md)
for what clients see and [Outbound requests](../security/egress.md) for the egress rules.

| Setting | Default | Read by | Meaning |
|---|---|---|---|
| `SPEECH_SECRET_KEY` | empty | API, housekeeper; an inference daemon only for a job on a remote engine | The deployment's key that encrypts webhook signing secrets (and, since 0.4.0, fetch URLs and vendor credentials) in the database (AES-256-GCM with a key derived from it; vendor credentials with a key derived for them alone). At least 32 characters; generate one with `openssl rand -base64 48`. Unset: creating an endpoint answers `503 webhooks_unavailable`, and a housekeeper without it does not deliver (it logs a warning at start) |
| `SPEECH_PREVIOUS_SECRET_KEYS` | empty | API, housekeeper; an inference daemon only for a job on a remote engine | Earlier keys, comma-separated, still used to open secrets, so the key can be rotated: put the old key here, set the new one, then rotate each endpoint's secret |
| `SPEECH_SECRET_KEY_FILE`, `SPEECH_PREVIOUS_SECRET_KEYS_FILE` (added in 0.4.0) | unset | the same | [Files](#secrets-from-files) that hold them |
| `EGRESS_ALLOW_CIDRS` | empty | API, housekeeper, `tenants set` | Networks (comma-separated CIDRs) a webhook may reach although they are not public, for example `10.20.0.0/16` for a receiver on your own network. Cloud metadata addresses stay refused |
| `EGRESS_TENANT_DEFAULT` | `inherit` | API, housekeeper | Added in 0.3.0. What a tenant without its own egress allowance (`tenants set --egress-allow`) may reach of `EGRESS_ALLOW_CIDRS`: `inherit` all of it (as before 0.3.0) or `none` (public addresses only). A tenant's own allowance only narrows the deployment's |
| `WEBHOOK_ALLOW_HTTP_LOOPBACK` | `false` | API, housekeeper | Accept plain `http` URLs whose host resolves only to loopback addresses (that also need `EGRESS_ALLOW_CIDRS=127.0.0.0/8` or `::1/128`). For development |
| `WEBHOOK_MAX_ENDPOINTS_PER_TENANT` | `20` | API | Endpoints one tenant may register (1 to 1000) |
| `WEBHOOK_SENDS_PER_MINUTE` | `10` | API | Added in 0.3.0. `POST .../test` and `POST .../redeliver` calls of one tenant together, per minute, over all API processes (0 to 100000; `0`: no limit of its own besides the general request limits) |
| `WEBHOOKS_ENABLED` | `true` | API | Added in 0.4.0. `false`: no endpoint can be created and no signing secret rotated (503 `webhooks_unavailable`). [The local profile](local-profile.md) sets it |
| `WEBHOOK_DELIVERY_ENABLED` | `true` | housekeeper | Housekeeper: deliver webhooks. Since 0.2.0 only the housekeeper reads it; `false` turns delivery off for the deployment (deliveries wait) |
| `WEBHOOK_FILE_EXPIRING_HOURS` | `24` | housekeeper | Added in 0.3.0. Send `file.expiring` this many hours before a file's `expires_at`, to endpoints subscribed to it (0 to 720; `0`: never). Not for a file created with `notify_before_expiry: false` |
| `WEBHOOK_TIMEOUT_SECS` | `10` | housekeeper | One attempt: resolve, connect, send and read the answer, at most this long (1 to 60) |
| `WEBHOOK_RETRY_SCHEDULE` | `10,60,300,1800,7200,21600,43200` | housekeeper | Seconds before each retry; one attempt more than delays. 1 to 20 delays, each at most 7 days |
| `WEBHOOK_CONCURRENCY` | `8` | housekeeper | Requests one housekeeper sends at once; one tenant gets at most half of them |
| `WEBHOOK_MAX_IN_FLIGHT_PER_ENDPOINT` | `4` | housekeeper | Requests in flight to one endpoint across all housekeepers |
| `WEBHOOK_POLL_SECS` | `2` | housekeeper | How often the housekeeper looks for new events and due deliveries |
| `WEBHOOK_DISABLE_AFTER_DAYS` | `3` | housekeeper | An endpoint whose attempts have all failed this long is turned off (`disabled_reason: failing`) |
| `WEBHOOK_DELIVERIES_KEEP_DAYS` | `30` | housekeeper | Finished deliveries and dispatched outbox events older than this are deleted by the housekeeper's retention sweep. Pending deliveries are kept |

The secret key is a secret: give it like `DATABASE_PASSWORD`, never in an image. Losing it makes
the stored signing secrets unreadable: set a new key and rotate every endpoint's secret.

## Fetch by URL

Added in 0.4.0; see [Fetch by URL](fetch-by-url.md). Read by the API (it checks a URL when a file is
created) and the housekeeper (it checks again and downloads). Give both the same values, and
`SPEECH_SECRET_KEY`, which seals the URL. Without the key the API answers `503
url_fetch_unavailable` and the housekeeper fetches nothing.

| Setting | Default | Meaning |
|---|---|---|
| `URL_FETCH_ENABLED` | `false` | Accept a URL on `POST /v1/files` and fetch it. Off: `422 url_not_allowed` |
| `URL_FETCH_PREFIXES` | empty | What may be fetched: comma-separated prefixes such as `https://media.example.com/in/`, each ending in `/`. Empty: nothing |
| `URL_FETCH_TENANT_DEFAULT` | `none` | What a tenant without its own list (`tenants set --url-fetch-prefixes`) may fetch: `none` nothing, `inherit` every prefix above |
| `URL_FETCH_ALLOW_CIDRS` | empty | Private, loopback or link-local networks (comma-separated CIDRs) a fetch may reach. Separate from `EGRESS_ALLOW_CIDRS`. Cloud metadata addresses stay refused |
| `URL_FETCH_ALLOW_HTTP_LOOPBACK` | `false` | Accept `http://` prefixes whose host is loopback (that also need `URL_FETCH_ALLOW_CIDRS=127.0.0.0/8` or `::1/128`). For development |
| `URL_FETCH_MAX_BYTES` | `2147483648` | The largest file, in bytes (at least 1024) |
| `URL_FETCH_TIMEOUT_SECS` | `1800` | One whole attempt (5 to 21600) |
| `URL_FETCH_READ_TIMEOUT_SECS` | `30` | One step of an attempt: connect, TLS, the answer's head, each read (1 to 600) |
| `URL_FETCH_MAX_ATTEMPTS` | `3` | Attempts before the fetch fails (1 to 10) |
| `URL_FETCH_CONCURRENCY` | `2` | Fetches one housekeeper runs at once (1 to 32) |
| `URL_FETCH_POLL_SECS` | `5` | How often the housekeeper looks for due fetches (above 0, at most 300) |
| `URL_FETCH_MAX_AGE_SECS` | `86400` | The retention sweep fails a fetch still pending after this long (3600 to 2592000). Never less than all attempts with their waits can take |

## Remote engines

Added in 0.4.0; see [Remote engines](remote-engines.md). Read by the API (whether remote models
are shown and planned, and the secret key to seal a tenant's credential), the inference daemons
(they call the vendors and open the credentials with `SPEECH_SECRET_KEY`) and `specivo-speech
remote`. Give the API and the inference daemons the same values.

| Setting | Default | Read by | Meaning |
|---|---|---|---|
| `REMOTE_ENGINES_ENABLED` | `false` | API, inference daemon, `remote show` | The deployment's switch. Off: no remote model is registered, shown, planned or called, whatever tenants, keys and requests say |
| `REMOTE_ENGINES_ALLOW_CIDRS` | empty | inference daemon, `remote credentials add` | Private, loopback or link-local networks (comma-separated CIDRs) a deployment credential's endpoint may reach (a self-hosted server). Tenant credentials reach public addresses only. Cloud metadata addresses stay refused |
| `REMOTE_ENGINES_ALLOW_HTTP_LOOPBACK` | `false` | inference daemon, `remote credentials add` | Accept a plain `http` endpoint for a deployment credential when its host resolves only to loopback (also in `REMOTE_ENGINES_ALLOW_CIDRS`). For development and tests |
| `REMOTE_CONNECT_TIMEOUT_SECS` | `10` | inference daemon | Resolving and connecting to the vendor, at most this long (1 to 120) |
| `REMOTE_REQUEST_BASE_SECS` | `60` | inference daemon | One call may take this long plus half the chunk's duration (5 to 3600) |
| `REMOTE_REQUEST_MAX_SECS` | `1800` | inference daemon | ... but never longer than this (10 to 21600) |
| `REMOTE_MAX_RESPONSE_BYTES` | `8388608` | inference daemon | The largest answer read from a vendor; a longer one fails the stage (`remote_refused`) |

## Retention

Added in 0.2.0. Read by the API (the periods of new files and jobs, the caps of requests), the
housekeeper (receipts, tombstones, usage records) and `specivo-speech tenants set` (the caps).
[Retention and deletion](retention.md) explains them. `0` means kept until deleted. A default of
`0` needs a cap of `0`, and a cap of `0` means no cap. A default above its cap stops the process
at start.

| Setting | Default | Meaning |
|---|---|---|
| `RETENTION_SOURCE_HOURS` | `24` | An upload is kept this long after its last job ended |
| `RETENTION_SOURCE_MAX_HOURS` | `720` | The longest a tenant (`tenants set --source-hours`) or an upload (`ttl_seconds`) may ask for |
| `RETENTION_OUTPUT_DAYS` | `7` | A conversion's or an edit's output, from when it was made |
| `RETENTION_OUTPUT_MAX_DAYS` | `90` | The longest a tenant may ask for |
| `RETENTION_TRANSCRIPT_DAYS` | `30` | A transcript, from when it was stored |
| `RETENTION_TRANSCRIPT_MAX_DAYS` | `365` | The longest a tenant or a request (`retention.transcript_days`) may ask for |
| `RETENTION_JOB_DAYS` | `90` | A job's record, from when the job ended |
| `RETENTION_JOB_MAX_DAYS` | `365` | The longest a tenant may ask for. File tombstones are kept this long too (at least 7 days) |
| `RETENTION_RECEIPT_DAYS` | `365` | Deletion receipts, from when they were written |
| `RETENTION_USAGE_MONTHS` | `13` | Usage records: the current UTC month and this many whole months before it (1 to 1200; `0`: kept for ever). Added in 0.4.0 ([Usage records](retention.md#usage-records)) |

## Housekeeper

Added in 0.2.0. Read by `specivo-speech housekeeper`, with the database, blob store, blob sweep,
webhook and retention settings.

| Setting | Default | Meaning |
|---|---|---|
| `HOUSEKEEPER_SWEEP_SECS` | `300` | How often the retention sweep runs (expiry, receipts, idempotency keys, recognize calls of a killed process, old deliveries, tenant purges) |
| `HOUSEKEEPER_SWEEP_BATCH` | `500` | Rows per step and query (1 to 10000) |
| `HOUSEKEEPER_SWEEP_MAX_SECS` | `120` | Longest retention sweep run; the rest waits for the next one |
| `MIGRATE_ON_START` | `true` | Migrate at start, as the other processes do |

## Realtime worker

| Setting | Default | Meaning |
|---|---|---|
| `REALTIME_HOST` | `0.0.0.0` | Address to listen on |
| `REALTIME_PORT` | `8000` | Port to listen on |
| `REALTIME_MODELS` | empty | Added in 0.2.0. The pinned models: catalogue ids, comma-separated (at most 8), each with the capability `recognize` (`gigaam-v4-ctc`, `whisper-base`, `whisper-small`). Loaded at start and kept warm; the first is the default of a request without `model` and `language`. Install them first. Empty means `REALTIME_MODEL` alone |
| `REALTIME_MODEL` | `gigaam-v4-ctc` | Deprecated in 0.2.0: one pinned model, read only when `REALTIME_MODELS` is empty |
| `REALTIME_MEMORY_BUDGET_MB` | `0` | Added in 0.2.0. Memory in MB the pinned models on the CPU may take together: their catalogue `memory_mb`, plus the largest `decode_mb` among them (Whisper's for a batch of one window). `0` means no check (size the container instead). Pinned models that do not fit keep the worker not ready (`/readyz` 503) and the log says why |
| `REALTIME_GPU_MEMORY_BUDGET_MB` | `0` | Added in 0.2.0. The same for pinned models on a CUDA card. `0` means 90 % of the card |
| `REALTIME_COMPUTE_TYPE` | `int8` | Added in 0.2.0. Quantization of a pinned Whisper model (CTranslate2): `int8` on a CPU, `float16` on a GPU. GigaAM ignores it |
| `RECOGNIZE_MAX_SECONDS` | `45` | Longest audio accepted (at most 60) |
| `RECOGNIZE_WINDOW_SECONDS` | `22` | Audio longer than this (8 to 25) is cut at pauses and recognised window by window |
| `RECOGNIZE_MAX_BYTES` | `2097152` | Largest request body |
| `RECOGNIZE_MAX_WAITING` | `2` | Requests that may wait for each pinned model (for all of them with `REALTIME_SHARED_GATE`). One tenant alone may fill the room; a request of another tenant then takes the place of the newest waiting request of the tenant holding at least two places more (the running request counts as one), and that request answers `503 busy`. The model passes to tenants in turn |
| `RECOGNIZE_WAIT_SECONDS` | `2` | How long a request waits for the model |
| `RECOGNIZE_DEADLINE_SECONDS` | `8` | Deadline for audio up to one window (504 `deadline_exceeded` after it) |
| `RECOGNIZE_LONG_DEADLINE_SECONDS` | `20` | Deadline for longer audio |
| `RECOGNIZE_SILENCE_DBFS` | `-55` | Level below which audio counts as silence |
| `RECOGNIZE_KEEPWARM_SECS` | `60` | Seconds without a request before a short throw-away recognition keeps a pinned model resident (each model on its own). `0` turns it off |
| `REALTIME_SHARED_GATE` | `false` | Added in 0.3.0. `true`: one gate for every pinned model, so one recognition runs at a time on the worker and `RECOGNIZE_MAX_WAITING` is one waiting room for all of them. For a CPU host where two models recognising at once both run slower and miss their deadline. Keep-warm runs only while nothing recognises or waits. `false`: a gate per model, as before |
| `REALTIME_DB_POOL_*` | | See [Connection pools](#connection-pools) |

## Logs, metrics and tracing

Added in 0.3.0. Read by every process. [Monitoring](monitoring.md) lists the
metrics, the probes, the example dashboard and the alert rules.

| Setting | Default | Meaning |
|---|---|---|
| `LOG_FORMAT` | `text` | `text`: one line per record, with ` request_id=… job_id=…` when they are set. `json`: one JSON object per line, also for the HTTP server's lines |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `METRICS_PORT` | `0` | Port of the process's probe server (`/metrics`, `/healthz`, `/readyz`, no key check). `0` starts none. The compose examples set `9400` and do not publish it |
| `METRICS_HOST` | `127.0.0.1` | Address of the probe server. Set `0.0.0.0` in a container so Prometheus can reach it, and never publish the port |
| `METRICS_TENANT_LABEL` | `false` | Add the tenant id (never its name) as the `tenant` label of `speech_audio_seconds_processed_total` and `speech_media_seconds_total` |
| `OTEL_ENABLED` | `false` | Export OpenTelemetry spans over OTLP/HTTP. The images have what it needs; an installation from the package needs the `otel` extra, and without it the process stops at start. The exporter reads the standard `OTEL_EXPORTER_OTLP_*` variables |
| `OTEL_SERVICE_NAME` | empty | Empty means `specivo-speech-<process>`, with the [process name](monitoring.md#process-names) |

## Removed settings

These were read by builds before 0.1.0 and are ignored now: `API_KEY`, `WEB_UI_ENABLED`,
`MACHINE_CONTROL_ENABLED`, `SAMPLES_DIR`, `UPLOADS_DIR`, `TRANSCRIPTS_DIR`, `UPLOAD_DIR`,
`TRANSCRIPT_DIR`, `STALE_CLAIM_SECS`, `CLAIM_HEARTBEAT_SECS`, `DEFAULT_MODEL`, `ENABLED_MODELS`,
`PRELOAD_MODEL`, `API_ROOT_PATH`, `API_PROXY_HEADERS` and `API_FORWARDED_ALLOW_IPS`.

## What's next

- [Blob storage](blob-storage.md)
- [Production checklist](production.md)

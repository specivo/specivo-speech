# Architecture overview

Specivo Speech is one Python package (`specivo_speech`) with one command, `specivo-speech`.
Every process is the same code started with a different subcommand, and the container images
differ only in which libraries they carry. This page shows the processes and how they talk to
each other. The pages that follow go into a job's life, the queue, the stage pipeline, model
routing, the realtime worker and the deployment profiles.

## Processes

| Command | Process | Database role (0.3.0) | Talks to | Carries |
|---|---|---|---|---|
| `specivo-speech api` | The HTTP API (`/v1`) | `speech_api` | PostgreSQL, blob store | Runs no model, ffmpeg or ffprobe |
| `specivo-speech daemon` | Batch worker: claims jobs of its pools (`WORKER_POOLS`) | `speech_worker`; `speech_media` with the media pool only | PostgreSQL, blob store, models directory (read only) | ffmpeg for the `media` pool (a transcription's prepare stage, conversion and edit jobs), the engines and the model pool for the `inference` pool |
| `specivo-speech realtime` | Synchronous recognition of short audio (`POST /v1/recognize`) with several pinned models | `speech_realtime` | PostgreSQL (key lookup and usage records), models directory (read only) | The engines of its pinned models, ffmpeg for decoding through pipes |
| `specivo-speech housekeeper` | Added in 0.2.0. Webhook delivery, the retention sweep (expiry, tenant purges, `file.expiring` notices, the audit log's expiry), the blob sweep, the queue gauges and, since 0.4.0, fetches by URL | `speech_housekeeper` | PostgreSQL, blob store, webhook receivers and file servers (the only process that calls addresses chosen by tenants) | No model, no ffmpeg |
| `specivo-speech local` | Added in 0.4.0. The API, recognize, an inference and a media worker and the housekeeper in one process, for one person on one computer ([One process on one computer](deployment.md#one-process-on-one-computer)) | none (SQLite) | its data directory | |
| `specivo-speech migrate` | Applies the database schema (Alembic) and grants the process roles their rights again | schema owner | PostgreSQL | |
| `specivo-speech tenants`, `keys`, `audit`, `roles` | Operator commands for tenants (including `tenants purge`, quotas and usage), API keys, the audit log and the process roles | schema owner | PostgreSQL | |
| `specivo-speech retention backfill` | Added in 0.2.0. Gives data stored before 0.2.0 an expiry | schema owner | PostgreSQL | |
| `specivo-speech doctor` | Added in 0.3.0. Checks one process's hardening in its own container ([The doctor command](../operators/doctor.md)) | the process's role | PostgreSQL (optional) | |
| `specivo-speech models` | Lists, installs and verifies models | none | Models directory (the only writer), the model hub | |

A daemon runs both pools by default (`WORKER_POOLS=inference,media`), so one daemon takes a
job from upload to transcript. The deployment profiles split them: a daemon with
`WORKER_POOLS=media` only runs ffmpeg and loads no model, and a daemon with
`WORKER_POOLS=inference` only runs models and never starts ffmpeg. A deployment can have several
inference pools, for example `gpu` and `cpu`, and the planner picks one for each job
([Pools](model-routing.md#pools)).

```mermaid
flowchart LR
  C["Client"] -->|"HTTPS, Bearer key"| A["api<br/>/v1<br/>role speech_api"]
  C -->|"short audio"| R["realtime<br/>/v1/recognize<br/>role speech_realtime"]
  subgraph Workers["Batch daemons"]
    M["daemon<br/>pool media<br/>(ffmpeg in a sandbox)<br/>role speech_media"]
    I["daemon<br/>pool inference<br/>(models)<br/>role speech_worker"]
  end
  A --> D[("PostgreSQL<br/>rows, queue, NOTIFY")]
  A --> B[("Blob store<br/>local directory or S3")]
  M --> D
  M --> B
  I --> D
  I --> B
  I --> MD[("Models directory<br/>read only")]
  R --> D
  R --> MD
  H["housekeeper<br/>webhooks, expiry,<br/>purges, blob sweep<br/>role speech_housekeeper"] --> D
  H --> B
  H -->|"signed HTTPS POST"| WR["Webhook receivers"]
  FS["File servers<br/>(fetch by URL)"] -->|"HTTPS GET"| H
  OP["specivo-speech models install"] -->|"the only writer"| MD
  MIG["migrate, operator commands<br/>schema owner"] --> D
```

Since 0.3.0 each process connects to PostgreSQL as a role of its own with only the rights it
needs: a media worker cannot read API keys, and no process can change the schema
or the audit log. The schema owner runs `migrate` and the operator's commands. See
[Database roles](../security/database-roles.md).

## How the processes talk

Nothing calls a worker. The processes share two stores, and every hand-over between them is a
row in PostgreSQL:

- **PostgreSQL is the only coordination point.** A job is a row of the `jobs` table. Workers
  claim rows with `FOR UPDATE SKIP LOCKED`, hold them with a lease that a heartbeat extends, and
  write every result conditionally on still holding the claim. Whatever makes a job claimable
  sends `NOTIFY speech_jobs_<pool>` in the same transaction; daemons `LISTEN` on a dedicated
  connection and also poll every `QUEUE_POLL_SECS` (5 s), so a lost notification only delays a
  job. Behind a transaction pooler (`DATABASE_POOLER=transaction`) the daemons do not listen
  and only poll. Nothing else depends on a session: no session settings, no session advisory
  locks (the sweeps take run leases, rows of `service_leases`), no prepared statements. See
  [The queue](queue.md) and [The database](../operators/database.md).
- **The blob store holds the bytes.** Uploads, the prepared recognition audio, stage
  checkpoints and transcripts are blobs under `t/<tenant_id>/...`; the keys contain only ids,
  never a client's file name. A blob is stored before its row is committed, and the row is the
  truth: a sweep in the housekeeper removes blobs that have had no row for `BLOB_ORPHAN_GRACE_SECS`
  (24 hours). The store is a local directory (`BLOB_STORE=local`) or S3-compatible object
  storage (`BLOB_STORE=s3`); both pass the same contract tests.
- **Workers register in the `workers` table.** Each daemon writes its pools, its state, the
  models it has installed and can load, and the models it has loaded. The API reads this to
  decide at submit which model runs each stage, and to answer `GET /v1/capabilities` and
  `GET /v1/admin/status`. See [Model routing](model-routing.md).
- **The models directory holds the weights.** Only `specivo-speech models install` writes it.
  Workers mount it read only and load nothing that is not installed and verified.

| Table | What it carries between processes |
|---|---|
| `jobs` | The queue: status, pool, plan, stage records, lease, attempts, hand-backs, lease losses, cancel flag, result or error; since 0.3.0 its audio length for the quotas (`audio_ms`), the trace context of the request that made it (`trace_parent`) and the webhook endpoint it names |
| `job_events` | A job's history (`created`, `claimed`, `prepared`, `handed_over`, `stage_finished`, `handed_back`, `lease_lost`, ...), shown by `GET /v1/jobs/{id}/events` |
| `files` | Uploads, the prepared recognition copies derived from them and the outputs of conversion and edit jobs (added in 0.2.0), with the probe result and the expiry; deleted files stay as tombstones without name, client reference, metadata or checksum |
| `url_fetches` | Added in 0.4.0. One row per [fetch by URL](../operators/fetch-by-url.md): the sealed URL (until the fetch ends), its host, the attempts, the next attempt, the lease of the housekeeper that runs it, and the last failure |
| `deletion_receipts` | Added in 0.2.0. One row per deletion: cause (`api`, `job_delete`, `delete_source`, `retention`, `expiry`, `purge`), key or job, the file, transcript and job ids, counts, blobs to remove and removed. The audit trail of deletions |
| `transcripts` | One row per transcript, with its expiry; the document itself is a zstd-compressed blob. An expired or deleted transcript stays as a tombstone (`410`) until its job record goes |
| `usage_records` | One row per succeeded job and per answered realtime call: key, model, audio and compute time. Kept when a tenant is purged, deleted after `RETENTION_USAGE_MONTHS` (13). Since 0.3.0 they feed the audio quotas and `GET /v1/usage` |
| `recognize_calls` | The audio of recognize calls in flight, for tenants with a daily recognize quota; a call's usage record replaces its row |
| `workers` | Live workers, their pools, state and models; since 0.3.0 the encoders a media worker's ffmpeg has and the muxers it lacks, which decide whether a conversion preset is available |
| `idempotency_keys` | Responses of creates, replayed for 24 hours |
| `outbox_events` | `job.succeeded`, `job.failed` and `job.cancelled`, written in the transaction that ends the job; the housekeeper's webhook dispatcher fans each one out (added in 0.2.0). Since 0.3.0 also `job.deleted`, `file.deleted` and `file.expiring`, and the endpoint a job named; since 0.4.0 `transcript.deleted` |
| `webhook_endpoints`, `webhook_deliveries` | Added in 0.2.0. Each tenant's receivers (URL, events, sealed secret, health) and one row per event and endpoint: status, attempts, next attempt, lease, last answer. See [The queue](queue.md#webhook-delivery) |
| `webhook_send_buckets` | Added in 0.4.0. The bucket of `WEBHOOK_SENDS_PER_MINUTE`: one row per tenant that called `test` or `redeliver`, with the time its bucket is full again |
| `tenants`, `api_keys` | Who may call, with which scopes; a tenant's own retention periods, quotas (added in 0.3.0) and webhook egress allowance (added in 0.3.0), and its status (`deleting` while the housekeeper purges it). A key may carry its own requests-per-minute limit |
| `audit_log`, `audit_settings` | Added in 0.3.0. One row per operator or security action, appended by the processes; expired, and cleared of a purged tenant's client addresses, only through functions the housekeeper's role runs. See [The audit log](../security/audit-log.md) |

## Rules that hold everywhere

- **The API never runs a model, ffmpeg or ffprobe.** An import check in the test suite keeps
  engine code out of the API package. Probing a file is the first step of its job, in a media
  worker, so a slow model or a hostile file cannot stall the API.
- **No transaction stays open across slow work.** A model load, an ffmpeg run or a recognition
  happens between short transactions; the heartbeat runs on its own connection.
- **The realtime worker never touches the job queue** and writes no audio or text anywhere: the
  request body is decoded in memory, recognised and dropped. It is a separate process so a short
  request never waits behind a long file or a model swap. Since 0.2.0 it serves `/v1/recognize`
  with the API's key check and error body, loads its pinned models (`REALTIME_MODELS`) through
  the same model pool and stage adapters as the inference daemon (as warm models: never
  unloaded), gives each model its own gate, and writes one usage record per answered call.
  Since 0.3.0 the gate's waiting room is shared fairly between tenants; see
  [Realtime recognition inside](realtime.md).
- **Every tenant's data is filtered by tenant.** Repository functions take a tenant context and
  a statement guard checks every query in the tests. See
  [Tenants, keys and scopes](../security/tenants-and-keys.md).
- **Only the housekeeper calls addresses tenants choose.** Since 0.2.0 webhook deliveries, and
  since 0.4.0 fetches by URL, go out from the housekeeper alone; the API, the daemons and the realtime worker reach only PostgreSQL
  and the blob store (an S3 endpoint when `BLOB_STORE=s3`), and only `models install` reaches the
  model hub. So the compose examples keep the daemons on internal networks. See
  [Outbound requests](../security/egress.md).
- **Every setting is read in one place** (`core/settings.py`), from the environment or `.env`.
  Secrets are never printed by a settings `repr()`.

## Observing the processes

Added in 0.3.0. Every process can serve `GET /metrics` (Prometheus), `GET /healthz` and
`GET /readyz` on a probe port of its own (`METRICS_PORT`, off by default; `METRICS_HOST` is the
loopback unless set), with no key check, so keep that port on a private network. The API and the
realtime worker also serve `GET /metrics` on their service port, to a key with the `operator`
scope only. Each process exports its own counters; the deployment-wide queue gauges come from the
housekeeper alone, so a dashboard never adds up the same queue twice.

```mermaid
flowchart LR
  P["Prometheus"] -->|"probe port :9400<br/>no key, private network"| A["api"]
  P --> R["realtime"]
  P --> W["daemons"]
  P --> H["housekeeper<br/>(also the queue gauges)"]
  A -.->|"spans, OTLP/HTTP<br/>(optional)"| O["OpenTelemetry collector"]
  W -.->|"job span joins the request's trace<br/>through jobs.trace_parent"| O
```

With `OTEL_ENABLED=true`, the processes send OpenTelemetry spans: the HTTP
request, one `job` span per claim (the child of the request that created the job, through the
`traceparent` stored on it), `stage`, `model.load` and `media.tool`, and one
`webhook.delivery` span per attempt, in the trace of the event's job. Log lines carry the
request and job ids, as text or JSON (`LOG_FORMAT`). Logs, metrics and spans never carry
transcript text, file names, client references, metadata or audio. See
[Monitoring](../operators/monitoring.md).

## Code layout

| Package | Responsibility |
|---|---|
| `api/` | FastAPI app, `/v1` routers, request and response schemas, services |
| `core/` | Settings, key helpers, ids (UUID v7), tenant context, errors, quotas, the time map, logs, metrics, tracing and the probe server (added in 0.3.0) |
| `store/` | Tables, engines, repositories, the tenant guard, Alembic migrations, the process roles and the audit log (added in 0.3.0) |
| `blob/` | The blob store: key layout, local directory, S3, orphan sweep, scratch copies |
| `queue/` | Claims, leases, heartbeats, hand-back, lease recovery, failures and backoff, wake-ups |
| `media/` | The one path that starts ffmpeg and ffprobe, its policy and sandbox; probe, prepare, conversions with their output checks, edits on raw PCM with their measurements (added in 0.2.0) |
| `stages/` | Stage protocols, their types and errors, the checkpoint codec |
| `pipeline/` | The stage runner, the planner, the chunk planner, assembly into one timeline |
| `engines/` | One adapter per module: voice activity, Whisper and GigaAM recognition, alignment, diarization; the model pool with its memory budget (added in 0.2.0) |
| `registry/` | The model catalogue, what is installed, `models install` and `verify` |
| `transcript/` | Transcript format version 1, its storage and the VTT, SRT and text exports |
| `housekeeper/` | Added in 0.2.0. The housekeeper process: retention sweep, tenant purges, the blob sweep and webhook delivery loops, and the retention backfill |
| `webhooks/` | Added in 0.2.0. Signing, the egress checks and the delivery dispatcher |
| `workers/` | The batch daemon and the job steps: prepare, conversion and edit jobs in the media pool, transcription in the inference pool |
| `realtime/` | The realtime recognize worker, its fair gate and its status route |
| `cli/` | The `specivo-speech` command |
| `doctor/` | Added in 0.3.0. The checks of `specivo-speech doctor` |

The import rules between these packages are checked by import-linter on every `make lint`:
for example `engines` import only `core`, `registry` and `stages`, `api` never imports an
engine, and only `blob` imports the S3 client.

## What's next

- [A job's life](job-lifecycle.md): one transcription from upload to transcript.
- [The queue](queue.md): states, leases, hand-back, ageing and tenant turns.
- [Security model](../security/index.md): what each boundary protects.

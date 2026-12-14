# Upgrading

This page lists what each release asks of an operator, newest first. Read the section of every
release between yours and the new one, and the release's entry in
[`CHANGELOG.md`](https://github.com/specivo/specivo-speech/blob/main/CHANGELOG.md).

## How an upgrade goes

1. **Build the new images** from the new release tag, and scan them
   ([Production checklist](operators/production.md#build-from-a-tag-and-scan-what-you-build)).
2. **Install models first**, when the release needs new ones, on every inference worker's models
   directory: `docker compose run --rm models install ...`. Workers never download.
3. **Stop the daemons.** On SIGTERM each one hands its job back to the queue without spending an
   attempt; finished stages are kept as checkpoints.
4. **Migrate** the database: `specivo-speech migrate` with the schema owner's role. A deployment
   whose API still connects as the schema owner may let it do this at start
   (`MIGRATE_ON_START=true`, the default); with the process roles of 0.3.0 the compose examples
   set `false` and run a migrate service instead. Several processes may start at once:
   an advisory lock serialises the migration.
5. **Start the API, then the workers.**
6. **Check** `GET /readyz`, then `GET /v1/admin/status` with the operator's key: every worker
   should report the new `version`.

`specivo-speech migrate --status` shows the database's revision and the newest one. With
`MIGRATE_ON_START=false`, a process refuses to start against an older schema, with a message
that names both revisions and the command to run.

### The rules from 0.1.0 on

- **Migrations only move forward.** Every schema change is a new Alembic revision. A revision
  that a release has shipped is never edited, so a database of any release upgrades with
  `specivo-speech migrate`.
- **`/v1` only grows.** Inside `/v1`, fields, endpoints and values are only added. CI compares
  the OpenAPI document with the one of the last release tag and fails on any removal. The
  transcript format works the same way: adding a field is a minor change, and removing or
  renaming one would be a new format version.
- **Deployment can still change.** Settings, the compose examples and the images may still
  change between releases. Each change an operator must act on is listed here.

## Upgrading to 0.4.0

0.4.0 adds files fetched by URL, remote engines, custom output formats, transcripts that follow an
edit, several inference pools, a local profile, secrets from files, and stricter containers
([New in 0.4.0](index.md#new-in-040)). Clients need no change. Operators replace the compose files,
stop the service for the migration, and check settings that had no effect before. Read the whole
section before you start.

### Before you start

- **Back up** the database (`pg_dump`) and the blob store. To go back to 0.3.0, restore both, or run
  `specivo-speech migrate --to 0009_worker_encoders` with the 0.4.0 image, all services stopped,
  before an older image starts. The second way loses the stored vendor credentials and fetches that
  still wait.
- **Plan a stop of the whole service.** The migration locks tables of running services (below). On a
  deployment with many jobs or usage records it can take minutes.
- **Check Docker Compose:** the compose files need 2.24.4 or newer (`docker compose version`).
- **Export old usage sums you still need.** The new setting `RETENTION_USAGE_MONTHS` (13) deletes
  usage records older than 13 whole months at the housekeeper's first sweep, for good. `0` keeps all
  ([Usage records](operators/retention.md#usage-records)).
- **Note the image tags** you run now, for a rollback.

### The migrations

Seven revisions, all run by one `specivo-speech migrate` in one transaction, so a lock is held until
the end. Each has a downgrade.

| Revision | Adds |
|---|---|
| `0010_url_fetches` | `url_fetches`, the files being fetched by URL |
| `0011_remote_engines` | `vendor_credentials`, `deployment_vendor_credentials`, `api_keys.remote_allowed` (false for every existing key), `usage_records.vendor_request_id` and `usage_records.call_failed` |
| `0012_service_leases` | `service_leases`, which let one housekeeper sweep at a time |
| `0013_reservations_and_parking` | `jobs.reserved_bytes`, `jobs.parked_at` and `recognize_calls`. Locks `jobs`. Parks the queued jobs of suspended tenants; conversions and edits already open reserve no storage |
| `0014_usage_sums_index` | A wider index on `usage_records`. Blocks writes to it while it is built |
| `0015_audit_hardening` | A trigger that lets only the schema owner write `cli` rows, and the functions that clear addresses and record a killed media tool. Clears the client addresses of tenants purged earlier; a downgrade does not bring them back |
| `0016_webhook_follow_ups` | `webhook_send_buckets`, `files.notify_before_expiry` (true for existing files) and a rebuilt index on `outbox_events`, locked meanwhile |

### Steps

Before you stop the service in step 7, change the database settings as
[below](#the-database-settings): 0.4.0 does not start with the old ones.

1. **Build the new images** from the tag and scan them.
2. **Copy the new compose files** of your profile and apply your edits again: compare them with what
    runs, do not overwrite blindly. What changed:
    - the API and the CPU daemons have a read-only root and disk volumes for temporary files
      (`api-scratch`, `daemon-scratch`). The API keeps uploads there while they arrive: up to 16 GiB
      with the default limits (8 uploads of 2 GiB);
    - each service has a metrics network of its own ([below](#the-metrics-networks));
    - `gpu-vm` publishes the API on `127.0.0.1` only. When clients on other machines reach it
      directly, set `HTTP_BIND` to the address of a private interface
      ([GPU machine](operators/deployment-profiles.md#gpu-machine));
    - each service is blanked of the secrets it must not hold, and of their `_FILE` settings.

    **A compose file of your own** with a read-only root needs `TMPDIR` for the API, set to a writable
    directory on a disk volume with that room. The API does not start when `TMPDIR` is not a writable
    directory ([Uploads](operators/blob-storage.md#uploads)).

3. **On a GPU machine with idle exit, replace three files together:** `compose.pool.yml`,
    `run-gpu-daemon.sh` and `speech-gpu.service`, then run `systemctl daemon-reload`. The daemon now
    marks an idle exit with code 99. The old script takes that for a failure, and the old unit then
    starts the daemon again instead of letting the machine stop
    ([Idle exit](operators/gpu-machine.md#idle-exit)).
4. **Read your `.env` line by line** (`local` and `gpu-vm`). Both examples passed only some settings
    to the containers; now the whole file reaches them, as in `cpu-server`. A line that had no effect
    until now takes effect, such as a `TENANT_*` quota, a `RETENTION_*` period, `UPLOAD_*`,
    `RECOGNIZE_*`, `WEBHOOK_*` or `LOG_LEVEL`. Remove what you do not want. Sizes that a compose file
    sets itself are not read from `.env`: `WHISPER_BATCH_SIZE` is 4 in the compose files of `local`
    and `cpu-server`; change it there.
5. **Check the secrets:**
    - every file that a `*_FILE` setting or `S3_CA_BUNDLE` names must be mounted into the services that
      read it;
    - a secret file must not be empty, readable by others, or writable by anyone but its owner. Else
      the process stops with a message that names the setting
      ([Secrets from files](operators/settings.md#secrets-from-files));
    - `SPEECH_DB_PASSWORD_<ROLE>_FILE` now wins when `SPEECH_DB_PASSWORD_<ROLE>` is set too. Before, the
      variable won. Make sure both hold the same password, or remove one;
    - the development passwords of the `local` example, `dev-<role>-password`, are refused unless
      `ENVIRONMENT=development`.
6. **Give the media workers the API's quotas.** `TENANT_STORAGE_GB` and
    `TENANT_MAX_QUEUED_AUDIO_HOURS` are now checked by the media worker too, once a file's real length
    is known. Set the same values for both, and restart both when you change them. With one `.env` for
    all services they already match.
7. **Stop every service**, the API and the housekeeper included, with the compose file that runs now.
    The daemons hand their jobs back to the queue.
8. **Migrate and grant the roles** as the schema owner:

    ```sh
    specivo-speech migrate
    specivo-speech roles grant
    specivo-speech roles list        # every role "ok"
    ```

    With the compose examples, run the migrate service alone, which does both:
    `docker compose run --rm speech-migrate` in `cpu-server`, `docker compose run --rm migrate` in
    `local` and `gpu-vm`. The grants are needed: the media worker now reads and writes transcripts,
    and the inference worker reads vendor credentials.

9. **Start everything on 0.4.0**, the API and the media workers together. A media worker of 0.3.0 next
    to a new API ignores `retime_transcript_id`, so the edit has no transcript, and custom formats and
    edits with one output per channel are refused with `422 preset_unavailable`.
10. **Check.**
    - `GET /readyz`, then `GET /v1/admin/status` with the operator's key: every worker reports `0.4.0`.
    - `specivo-speech doctor --process <name>` in each container
      ([The doctor command](operators/doctor.md)). Fix every `fail`.
    - `GET /v1/capabilities`: the models you use are still listed. On a CUDA card some may need a
      smaller batch ([below](#memory-on-a-cuda-card)).
    - One upload with a transcript.
11. **Update what watches the service:**
    - the process name of the media worker is `media`, no longer `daemon`, in `speech_build_info`, in
      JSON log lines and in traces (`specivo-speech-media`); a worker of both pools is
      `daemon+media`. Change filters and dashboards
      ([Process names](operators/monitoring.md#process-names));
    - log lines name an error's type and code, no longer its message. Alerts that search for the old
      text stay silent ([Errors in log lines](operators/monitoring.md#errors-in-log-lines));
    - with `LOG_FORMAT=json` the HTTP server's lines are JSON too;
    - recreate the observability example ([below](#the-metrics-networks)).
12. **Videos whose audio starts after the picture**, only when you edit them by transcript segment or
    with `retime_transcript_id`: their stored transcripts count from the first sound, and edits now
    count from the moment a player shows as 0. Such an edit can hit the wrong moment and still succeed. Before
    you edit one, delete its recognition copy (`GET /v1/files?role=recognition` lists them) or upload
    the video again, and transcribe it again.

### The database settings

The `POSTGRES_*` settings are no longer read. Replace them in every `.env`, also in the one of a GPU
machine that runs `compose.pool.yml`:

| 0.3.0 | 0.4.0 |
|---|---|
| `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB` | `DATABASE_URL=postgresql://HOST:PORT/DATABASE`. A URL with a user or password in it is refused |
| `POSTGRES_USER` | `DATABASE_USER` |
| `POSTGRES_PASSWORD`, `POSTGRES_PASSWORD_FILE` | `DATABASE_PASSWORD`, `DATABASE_PASSWORD_FILE` |

`compose.pool.yml` takes only `DATABASE_URL` of these; its role and password come from
`DB_ROLE_PREFIX` and `SPEECH_DB_PASSWORD_WORKER` as before.

**The bundled PostgreSQL** (`gpu-vm` and `local`) moved out of `compose.yml` into a file of its own.
To keep it and its data, name both files, and keep the old user and database names. These are the
0.3.0 defaults; use your own values when you had changed them:

```sh
COMPOSE_FILE=compose.yml:compose.postgres.yml
DATABASE_USER=transcribe
DATABASE_NAME=transcribe
DATABASE_PASSWORD=...          # the old POSTGRES_PASSWORD
```

`DATABASE_URL` is not needed then. Keep the compose project's name, or the new stack starts with an
empty volume. `doctor` warns that the owner is a superuser (`schema_owner`): everything works, and
[The database](operators/database.md#the-bundled-server) says how to move to a plain owner.

**Your own PostgreSQL** (`cpu-server`, or `gpu-vm` without the second file): set `DATABASE_URL` to a
host name the database has on the Docker networks of the profile. They are external and must exist
before `up` ([Your own server](operators/database.md#your-own-server)). The network that `cpu-server`
called `db_net` in 0.3.0 is now `speech_db` by default. To keep the old one:

```sh
SPEECH_DB_NETWORK=db_net
```

**Behind a pooler**, such as PgBouncer, also set:

```sh
DATABASE_POOLER=transaction    # or session: the pooler's mode
MIGRATION_DATABASE_URL=postgresql://db.example.test:5432/speech   # the server itself, for migrate
```

With `transaction`, remove `QUEUE_LISTEN=true`, which the 0.3.0 `.env.example` had: the daemons
refuse to start with both ([Poolers](operators/database.md#poolers)).

### What changes without a step

- **Times in transcripts.** A pause in a recording's timestamps, and the time before audio that
  starts late, now count as silence. New transcripts of such recordings have later times than old
  ones, and the silence counts as audio in quotas and usage
  ([The source's timeline](integrators/conversions.md#the-sources-timeline)). ffmpeg holds the
  silence of one gap in memory: at the default `MEDIA_TOOL_MEMORY_MB` of 1024 about one hour fits in a
  transcription and 10 minutes in a stereo edit or conversion. Raise it for recordings with longer
  gaps, together with the container's memory limit.
- **Quotas.** Conversions and edits reserve the expected size of their outputs, so a tenant close to
  `storage_gb` is refused earlier. A job can fail with `quota_exceeded` after it was accepted, when its
  file is longer than it seemed. A full pool refuses only tenants that already have their fair share
  of it. `Retry-After` of `queue_full` follows the tenant's own pace, from 5 seconds to 15 minutes
  ([Quotas and limits](operators/quotas.md)).
- **Suspended tenants.** Their queued jobs are parked and their webhooks are kept until `activate`, and
  then go out.
- **Webhooks.** `WEBHOOK_SENDS_PER_MINUTE` counts a tenant's `test` and `redeliver` calls over all API
  processes, no longer per process. The new event `transcript.deleted` reaches only endpoints that
  subscribe to it.
- **The failed-key throttle** lets a key that has worked pass for 24 hours, also from an address with
  many failures.
- **JSON bodies** are at most 64 KiB (`413 too_large`).
- **Short silences with `playback-aac`:** an edit range under 104 ms now fails with `range_too_short`.
- **Usage.** `audio_ms` of `GET /v1/usage` leaves out the calls to remote engines unless the sums are
  grouped by `kind`.
- **Metrics.** The API exports about a thousand `speech_http_*` series at 0 from its start, so
  `rate()` sees the first event ([Monitoring](operators/monitoring.md#series-that-exist-from-the-start)).
- **New features stay off** until you turn them on: [fetch by URL](operators/fetch-by-url.md), and
  [remote engines](operators/remote-engines.md#turning-it-on). No key and no tenant may use a vendor
  yet, and every job runs on your own workers as before.

### The metrics networks

- **Every profile** gives each service a metrics network of its own (`metrics_<service>`:
  `speech_metrics_<service>` in `cpu-server` and `gpu-vm`, `<project>_metrics_<service>` in
  `local`), created by `up`; nothing to create by hand.
- **Observability example:** Prometheus no longer joins `speech_net`. Remove a
  `compose.override.yml` that attached it to the database networks (the 0.3.0 workaround) and
  recreate the stack with the overlay of your deployment:
  `-f deploy/observability/compose.yml -f deploy/observability/profiles/<profile>.yml`
  ([The metrics networks](operators/monitoring.md#the-metrics-networks)). The targets moved to
  `deploy/observability/targets/`, and their label is now `service` (the compose service name)
  instead of `process`, which clashed with the `process` label of `speech_build_info`; update
  queries that used the target's `process` label. With your own `SPEECH_METRICS_NETWORKS` in
  the deployment's `.env`, pass the same value when you start the observability stack: it does
  not read that file.

### Memory on a CUDA card

The catalogue's CUDA figures are now measured, and state the decode memory too
([the figures](operators/models.md#the-catalogues-memory-figures)). A model is offered only when both
together fit the budget, 90 % of the card by default, and every Whisper model now counts for more than
its old estimate. At the default `WHISPER_BATCH_SIZE` of 16 the daemon leaves out, and names in its
log:

- `whisper-large-v3` and `whisper-th-large-v3-combined` on a card of 12 GB or less: set
  `WHISPER_BATCH_SIZE=12` on 12 GB, `8` on 11 GB;
- `whisper-medium` and `whisper-large-v3-turbo` on a 6 GB card, `whisper-small` on 4 GB: set `8`.

On a 16 GB card, `whisper-large-v3` with a large aligner and the speaker model no longer stays loaded
together, so each job loads models again; `WHISPER_BATCH_SIZE=8` avoids that. An overlay that sets a
CUDA `memory_mb` from the old estimates must be checked: add its `decode_mb`.

The model pool now also keeps the decode memory free for a model that is already loaded, on every
device, so a worker whose budget is tight may unload idle models more often.

## Upgrading to 0.3.0

0.3.0 adds quotas and admission control, metrics and tracing, the audit log, a database role
per process, a seccomp filter around the media tools, a remote GPU pool with idle exit, webhook
routing, and more ([New in 0.3.0](index.md#new-in-030)). It asks for one breaking change of
clients and several steps of operators. Read the whole section before you start.

### Before you start

- **Move realtime clients to `/v1/recognize`.** The 0.1.0 routes under `/api/v1/recognize` are
  gone ([details](#the-010-realtime-routes-are-removed)). Point a health check still on
  `/api/v1/recognize/health` at `GET /readyz`.
- **Back up** the database (`pg_dump`) and the blob store. The schema only moves forward; to go
  back to 0.2.0 you restore the dump, or run `specivo-speech migrate --to 0004_retention` before
  an older image starts.
- **Note the image tags** you run now, for a rollback.

### The migrations

Five revisions, all run by one `specivo-speech migrate` (or at start with
`MIGRATE_ON_START=true`). None of them backfills data, and each has a working downgrade.

| Revision | Adds |
|---|---|
| `0005_quotas` | `jobs.audio_ms`, the job's audio for the quotas. Jobs queued before the upgrade count 0 until their probe |
| `0006_job_trace` | `jobs.trace_parent`, the trace context of the request that created the job |
| `0007_audit_log` | The audit log, its settings row and the function that expires it |
| `0008_webhook_routing` | `jobs.webhook_endpoint_id`, `webhook_endpoints.is_default` (one default per tenant), `outbox_events.endpoint_id`, `files.expiry_notice_for` |
| `0009_worker_encoders` | `workers.encoders`, the conversion encoders a media worker found |

### Steps

1. **Build the new images** from the tag and scan them. The `api` image now carries numpy (the
   new `media` extra): the media worker of `local` and `gpu-vm` runs from it and did not start
   without it. The `cpu` image sets `MALLOC_ARENA_MAX=2` and `MALLOC_TRIM_THRESHOLD_=131072`.
2. **Copy the new compose file** you started from (`deploy/<profile>/`) and re-apply your edits
   (network names, limits, ports, image tag); diff it against what runs, do not overwrite
   blindly. What changed:
   - every service sets `METRICS_PORT=9400` and `METRICS_HOST=0.0.0.0` (not published), and the
     daemons, the media worker and the housekeeper have a health check on it;
   - a one-off migrate service (`migrate` in `local` and `gpu-vm`, `speech-migrate` in
     `cpu-server`) runs `migrate` and `roles grant --create` at every `up`, and every service
     connects as its own role with `MIGRATE_ON_START=false`; `make dev-key` runs through it;
   - in `cpu-server` the daemon, the media worker, the realtime worker, `models` and
     `speech-migrate` blank `SPEECH_SECRET_KEY` and `SPEECH_PREVIOUS_SECRET_KEYS`, and each
     service blanks the passwords it must not hold;
   - in `cpu-server` the realtime worker's `REALTIME_MEMORY_BUDGET_MB` is `2400` (was `2300`);
   - `gpu-vm`'s daemon and `models` drop their capabilities and set `no-new-privileges`; the
     daemon has no restart policy;
   - `MODELS_HOST_DIR` is commented out in `.env.example`. A `.env` that still sets it keeps the
     models there; remove the line to follow `SPEECH_DATA_DIR`.
3. **Set the role passwords.** Put five new random passwords in `.env`:
   `SPEECH_DB_PASSWORD_API`, `SPEECH_DB_PASSWORD_WORKER`, `SPEECH_DB_PASSWORD_MEDIA`,
   `SPEECH_DB_PASSWORD_REALTIME` and `SPEECH_DB_PASSWORD_HOUSEKEEPER` (or the `_FILE` variants).
   `.env.example` lists them (commented out) since 0.4.0; the `cpu-server` and `gpu-vm` examples refuse to start
   without them. On a shared PostgreSQL, check that `pg_hba.conf` admits the five new roles. Keep the schema owner's `POSTGRES_PASSWORD` for the migrate step and the
   operator's commands only.
4. **Review the settings** that 0.3.0 adds or changes ([Settings](operators/settings.md)):
   - Behind a reverse proxy, list the proxy in `FORWARDED_ALLOW_IPS`: the new failed-key
     throttle is keyed by client address, and without it every client shares the proxy's
     address.
   - Quotas you want ([Quotas and limits](operators/quotas.md)). Give `TENANT_AUDIO_HOURS_PER_DAY`
     and `_PER_MONTH` the same values on the API and the media daemons, and
     `TENANT_MAX_RUNNING_JOBS` on the daemons and the API.
   - Give each media daemon its own `SCRATCH_DIR` volume; never share one between them.
   - A realtime worker that pins `gigaam-v4-ctc` needs `REALTIME_MEMORY_BUDGET_MB` of at least
     2400: at 2300 it stays not ready. GigaAM's CPU decode figure is now 950 MB (was 800) and a
     daemon with `GIGAAM_BATCH_SIZE` above 4 counts it in proportion: check the daemon's budget.
     `GIGAAM_BATCH_SIZE` must now be 1 to 256.
   - GigaAM no longer sets torch to 2 threads for the whole process when `TORCH_NUM_THREADS` is
     empty: set `TORCH_NUM_THREADS` to the container's CPUs if you relied on it (the
     `cpu-server` example sets `2`).
   - A deployment shared by several tenants should set `EGRESS_TENANT_DEFAULT=none` and give
     each tenant that needs a private network its own allowance (`tenants set NAME
     --egress-allow CIDRS`). The default, `inherit`, keeps the 0.2.0 behaviour.
   - Media tools now run under a seccomp filter as well as Landlock. With
     `MEDIA_SANDBOX=required` (the default on Linux) a process that runs tools refuses to start
     when the filter cannot be installed. Docker's default profile allows it. On an
     architecture other than x86_64 or aarch64, or under a container profile that blocks
     `seccomp(2)`, set `MEDIA_SANDBOX=best_effort`.
   - A reverse proxy that routes exact paths must also send `GET /v1/recognize/status` to the
     realtime worker.
5. **Stop the daemons.** Each hands its job back to the queue.
6. **Migrate and create the roles** as the schema owner. It needs `CREATEROLE`; otherwise a DBA
   runs the output of `specivo-speech roles sql`:
   ```
   specivo-speech migrate
   specivo-speech roles grant --create
   specivo-speech roles list        # every role "ok"
   ```
   With the compose examples, run the migrate service alone:
   `docker compose run --rm speech-migrate` in `cpu-server`, `docker compose run --rm migrate` in
   `local` and `gpu-vm`. (A plain `docker compose up -d` also runs it first, then starts every
   service at once: steps 6 and 7 together.)
7. **Start the API, then the workers**, each as its role (`POSTGRES_USER=speech_<role>`, its
   password, `MIGRATE_ON_START=false`; the compose examples do this). Staying on the owner role
   works, but then the processes can change the schema and the audit log, and the doctor warns.
   Restart every media daemon, so it records its encoders: until one has, every conversion
   preset shows `unknown` in `GET /v1/capabilities`.
8. **Check.**
   - `specivo-speech doctor --process <api|daemon|media|realtime|housekeeper>` in each container
     ([The doctor command](operators/doctor.md)). Fix every `fail`; the warnings are your call.
   - `GET /readyz`, then `GET /v1/admin/status` with the operator's key: every worker reports
     `0.3.0`, and each media worker lists its `encoders`.
   - `GET /v1/capabilities`: the models are listed and `conversion_presets` shows what this
     deployment's ffmpeg can write.
   - One upload with a transcript.
9. **Optional:**
    - scrape the probe ports and use the example dashboard and alerts in `deploy/observability/`
      ([Monitoring](operators/monitoring.md)); tracing needs an image or install with the `otel`
      extra, which the shipped images do not include;
    - change the audit log's retention (365 days): `specivo-speech audit retention DAYS`, `0`
      keeps every row;
    - a data directory: set `SPEECH_DATA_DIR` to keep blobs (and PostgreSQL's data in `gpu-vm`
      and `local`) in one host folder instead of named volumes
      ([The data directory](operators/data-directory.md#moving-existing-volumes-into-the-folder));
      leaving it unset changes nothing;
    - idle exit and a remote GPU pool: `IDLE_EXIT_AFTER_SECS` (default `0`, off) and
      `deploy/gpu-vm/compose.pool.yml` ([The GPU machine](operators/gpu-machine.md)).

### What changes without a step

Clients and operators should know about these, though none needs an action.

- **Limits on by default.** A tenant may queue at most 1000 jobs (`429 queue_full` beyond), failed
  key lookups are throttled per client address (`429 rate_limited`), and ageing is on (a waiting
  job's priority rises by one every 30 minutes). Every other quota is off until you set it. A key
  that carries a rate limit is now limited, where 0.2.0 refused it with `403 forbidden`.
- **Retry is admitted again.** `POST /v1/jobs/{id}/retry` passes the queue limits and audio
  quotas like a new job.
- **Tenants take turns in the media pool** (`CLAIM_TENANT_TURNS`, default 8), so one tenant's
  conversions no longer hold back every other tenant's uploads. `0` restores the strict order.
- **Conversions fill timestamp gaps with silence.** An audio-only input of exact length with a
  gap now converts on every preset (before, the FLAC presets refused it with
  `media_check_failed`), and usage counts the samples the outputs hold. A preset whose encoder
  the deployment's ffmpeg lacks is refused at submit with `422 preset_unavailable`, no longer
  failed in the queue as `unsupported_input`.
- **Webhooks.** Existing endpoints are not the tenant's default, so events still go to every
  subscribed endpoint until a default is set. The new events (`job.deleted`, `file.deleted`,
  `file.expiring`) reach only endpoints that subscribe to them. `migrate` grants the housekeeper
  the right to write the `file.expiring` notices. `DELETE /v1/jobs/{id}` now always returns a
  `Deletion-Receipt`.
- **Jobs show when their transcript expires**, in `result.transcript_expires_at`.
- **The realtime worker** shares each model's waiting room fairly between tenants and hands the
  model to tenants in turn; a request that loses its place answers `503 busy` as before. The
  database pools are now settings whose defaults are the former fixed values: `API_DB_POOL_SIZE`
  (10), `API_DB_POOL_MAX_OVERFLOW` (20), `API_DB_POOL_TIMEOUT_SECS` (10), `REALTIME_DB_POOL_SIZE`
  (2), `REALTIME_DB_POOL_MAX_OVERFLOW` (4), `REALTIME_DB_POOL_TIMEOUT_SECS` (3, shorter than
  `RECOGNIZE_DEADLINE_SECONDS` or the worker refuses to start). `REALTIME_SHARED_GATE` (default
  `false`) runs one recognition at a time over every pinned model.
- **Settings the daemons no longer check.** A daemon (inference or media) no longer reads
  `SPEECH_SECRET_KEY`, `SPEECH_PREVIOUS_SECRET_KEYS`, `EGRESS_*`, `WEBHOOK_*`, `BLOB_SWEEP_*`,
  `BLOB_ORPHAN_GRACE_SECS`, `ROUTING_RULES` or `MAX_FILE_RETRIES`, so an invalid value there no
  longer stops it; the housekeeper (or, for the last two, the API) still refuses one. The API no
  longer reads the `BLOB_SWEEP_*` settings. The realtime worker loads the API's settings, so it
  still checks the webhook, egress and job settings. A `.env` shared by every service may keep
  them all ([Settings](operators/settings.md#which-process-reads-what)).
- **The database's clock** decides file and key expiry, a key's last use and a purge's leftover
  check, so a service host whose clock drifts no longer shifts them.
- **Memory figures.** Figures applied to a model from another of its class now show
  `measured: false` and `measured_as: <id>` in `GET /v1/capabilities` and `GET /v1/models`.
- **Models.** Four aligners whose weights' licence is unknown (Danish, Hebrew, Hindi, Croatian) are
  `status: experimental`; they still install only with `--accept-licence`. The Galician aligner
  is recorded as Apache-2.0 and no longer needs it.
- **Edits.** `GET /v1/edits/{id}/time-map` and operations by transcript segment are new
  ([Edits](integrators/edits.md#operations-by-transcript-segment)). A media daemon still on 0.2.0
  runs the new edit requests as before (the API resolves the segments to ranges).
- **Logs.** A failed job is logged with its stack and the exception types, no longer their
  messages. A daemon run natively under systemd now finds its `MemoryMax=` for the model budget:
  check the budgets with the start-up line `Model memory budget`
  ([Memory sizing](operators/deployment-profiles.md#memory-sizing)).

### The 0.1.0 realtime routes are removed

`POST /api/v1/recognize`, `GET /api/v1/recognize/health` and `GET /api/v1/recognize/status`,
deprecated in 0.2.0, are removed: the realtime worker answers them `404 not_found`. It serves
`POST /v1/recognize`, `GET /v1/recognize/status` (new in 0.3.0), `GET /healthz`, `GET /readyz`
and `GET /metrics`.

| 0.1.0 route | Use instead |
|---|---|
| `POST /api/v1/recognize` | `POST /v1/recognize` |
| `GET /api/v1/recognize/health` | `GET /readyz` |
| `GET /api/v1/recognize/status` | `GET /v1/recognize/status` with an `operator` key: per pinned model `ready`, `waiting`, `busy`, `idle_secs` and `load_error`, and the decode and body slots in use |

To move a client written for 0.1.0:

- change the path to `/v1/recognize`;
- switch on the `/v1` codes: `insufficient_scope` (was `forbidden`), `internal_error` (was
  `internal`), `model_unavailable` and `unsupported_language` (were `invalid_params`);
- read errors from the `/v1` body, which adds `retryable`, `details` and `fields`;
- send only the documented query parameters: unknown ones are refused with `422 invalid_params`;
- expect `words: null` when words were not asked for (0.1.0 left the field out), and
  `text_raw: null` from a model without a plain form.

A health check that still calls `/api/v1/recognize/health` now fails: point it at `GET /readyz`
(the `cpu-server` example has done so since 0.2.0).

## Upgrading to 0.2.0

0.2.0 adds a process (the housekeeper), three migrations and settings whose defaults delete
data, so plan the upgrade instead of only swapping images. The `/v1` API and the transcript
format only gained fields, endpoints and values; clients keep working, except that the 0.1.0
realtime routes are deprecated and go in 0.3.0. The steps, in order:

1. **Decide how long data is kept.** From 0.2.0 new uploads, outputs, transcripts and job records
   expire by default (24 hours after an upload's last job, 7, 30 and 90 days). Set the
   `RETENTION_*` settings, and plan each tenant's own periods, before the new API takes requests
   ([Retention and the housekeeper](#retention-and-the-housekeeper)).
2. **Build the images** from the tag `v0.2.0`. The `cpu` image now carries every CPU engine
   ([Images, the compose examples and settings](#images-the-compose-examples-and-settings)).
3. **Change the environment:**
   - remove `DEVICE` and `COMPUTE_TYPE` from a `.env` copied from the 0.1.0 example on CPU hosts;
   - set `SPEECH_SECRET_KEY` on the API and the housekeeper ([Webhooks](#webhooks));
   - when you stay on 0.2.0, remove the `WEBHOOK_*`, `EGRESS_*`, `SPEECH_SECRET_KEY`,
     `SPEECH_PREVIOUS_SECRET_KEYS` and `BLOB_SWEEP_*` settings from the daemons: a 0.2.0 daemon
     no longer uses them but still checks their values, and stops with exit code 2 on an invalid
     one (not needed when you go on to 0.3.0, whose daemons ignore them);
   - check the memory budgets, `WHISPER_BATCH_SIZE`, `TORCH_NUM_THREADS` and the containers'
     memory limits ([The model pool and memory](#the-model-pool-and-memory));
   - on the realtime worker, give it the API's `FORWARDED_ALLOW_IPS`, and set `REALTIME_MODELS`
     to pin several models (`REALTIME_MODEL` still works); its database role needs `INSERT` on
     `usage_records` ([Realtime recognition](#realtime-recognition));
   - with your own ffmpeg build, check it has the `libopus` and `aac` encoders, and give the
     media worker's scratch volume room for `MEDIA_MAX_OUTPUT_BYTES`
     ([Conversions](#conversions), [Edits and deletion](#edits-and-deletion));
   - add `0.0.0.0/0` to any key whose `allowed_cidrs` holds `::/0` meaning every client.
4. **Add the housekeeper service** and give only it a way out to webhook receivers; take the
   inference daemon off networks with egress. In `cpu-server` it moves to the media worker's
   network (`MEDIA_DB_NETWORK`), so its `POSTGRES_HOST` must name the database on that network;
   with S3, the daemons still need a network that reaches the store. Use an unversioned bucket,
   or a lifecycle rule that expires noncurrent versions.
5. **Install the models** the realtime worker pins, if they are new to it.
6. **Stop every 0.1.x daemon and the realtime worker.** A 0.1.x worker must not claim jobs the
   0.2.0 API plans: it would fail conversion and edit jobs and ignore language routing.
7. **Migrate:** `specivo-speech migrate` applies `0002_webhooks`, `0003_deletion_receipts` and
   `0004_retention` (or let the API do it at start).
8. **Start the API, then the daemons, the realtime worker and the housekeeper.** At the reverse
   proxy, route `/v1/recognize` to the realtime worker, and point its health check at `/readyz`.
9. **Check** `GET /readyz` and `GET /v1/admin/status`: every worker reports `0.2.0`, and the
   housekeeper is listed.
10. **Date the data stored before 0.2.0**, if it should expire too:
    `specivo-speech retention backfill --dry-run`, read it, then run it without `--dry-run`, and
    again once the open jobs it listed have ended
    ([Retention and the housekeeper](#retention-and-the-housekeeper)).
11. **Move realtime clients** from `/api/v1/recognize` to `/v1/recognize` before 0.3.0.

The sections below give the details of each change.

### Images, the compose examples and settings

- **The `cpu` image carries every CPU engine by default.** `CPU_ENGINE_EXTRA` now defaults to
  `daemon-cpu` (Whisper, the aligners, pyannote, Silero VAD and GigaAM); 0.1.0 defaulted to
  `gigaam`, which could run no batch job. Drop `--build-arg CPU_ENGINE_EXTRA=daemon-cpu` from
  your build commands (it still works). To keep the smaller realtime-only image, build with
  `--build-arg CPU_ENGINE_EXTRA=gigaam`. The image is larger than the 0.1.0 default.
- **`.env.example` no longer sets `DEVICE` and `COMPUTE_TYPE`**: each image sets its own
  (`cpu`/`int8`, `cuda`/`float16`). A `.env` copied from the 0.1.0 example still has
  `DEVICE=cuda` and `COMPUTE_TYPE=float16`: remove both lines, or keep them only on a GPU host.
  The `cpu-server` example now sets `DEVICE: cpu` on the realtime worker as well as the daemon,
  so a shared `.env` cannot move it to a GPU; drop a `DEVICE=cpu` you added as a workaround if
  you like.
- **`deploy/local`** runs the housekeeper in every stack (no profile needed), and its realtime
  worker has the `/readyz` health check of `cpu-server` and waits for a healthy API.
- **An invalid setting ends with exit code 2.** A value of the wrong type or out of range (for
  example `POSTGRES_PORT=abc` or `MEDIA_SANDBOX=strict`) now stops every command (`api`, `daemon`,
  `realtime`, `housekeeper`, `migrate`, `tenants`, `keys`, `models`) with
  `specivo-speech: invalid settings` and one line per variable (never a secret's value),
  and exit code 2. 0.1.0 printed a traceback and exited with 1. A supervisor that restarts on any non-zero
  exit code needs no change.

### The model pool and memory

- **Inference daemons keep several models loaded** (added in 0.2.0), within a memory budget:
  `WORKER_MEMORY_BUDGET_MB` for the CPU and Apple MPS, `WORKER_GPU_MEMORY_BUDGET_MB` for CUDA. `0`,
  the default, means 75 % of the container's memory limit (or of the machine's memory) and 90 % of
  the card. A model that cannot fit beside the warm models is not registered as loadable, so on a
  small container the default may leave out a model that 0.1.0 ran: the planner then answers
  `422 model_unavailable` (or `alignment_unavailable`) when no worker has it. Set the budget
  yourself in that case, when several processes share one host or card (each derives its default
  alone), and for a native service limited by a systemd `MemoryMax=` (not detected). The daemon
  logs its budget and where it came from at start
  ([Memory budget and warm models](operators/models.md#memory-budget-and-warm-models)).
- **`MODEL_IDLE_UNLOAD_SECS` counts per model.** When a worker finds no job, each model (warm
  ones excepted) unused that long is unloaded; 0.1.0 released all models once the worker had
  been idle that long. The default, `0`, still keeps them loaded.
- **New settings** whose defaults need no action: `WARM_MODELS` (loaded at start and never
  unloaded; one that cannot load or fit stops the daemon with exit code 2), `ALIGNERS_KEPT` (2),
  `CLAIM_AFFINITY_MAX_SKIP_SECS` (120) and `CLAIM_AFFINITY_WINDOW` (32).
- **Jobs of one priority may finish out of submission order.** An inference worker prefers a job
  whose models it has loaded, by up to `CLAIM_AFFINITY_MAX_SKIP_SECS` beyond the oldest job's
  turn. Priorities are never reordered; `0` turns affinity off
  ([The queue](architecture/queue.md#claim)).
- **Memory figures and the budget.** The catalogue's `memory_mb` now means what a loaded model
  holds, and a new `decode_mb` is the working memory a running job needs on top; the model pool
  counts the first for every loaded model and reserves the largest `decode_mb` of the running
  job's models. Both were measured on a CPU (`GET /v1/capabilities` shows `decode_mb`, a new
  optional field; the CUDA figures are still estimates). Whisper's `decode_mb` is for
  `WHISPER_BATCH_SIZE=16` and the pool scales it with your setting. **Check your budgets:** a model
  is only offered when `memory_mb` plus `decode_mb` fits `WORKER_MEMORY_BUDGET_MB`, and a
  whisper-small now needs 1150 + 8400 MB at the default batch (the old figure, 7500 MB, was a decode
  peak). Lower `WHISPER_BATCH_SIZE` (4 costs a CPU nothing) or raise the budget; the
  [memory sizing](operators/deployment-profiles.md#memory-sizing) lists the numbers. A catalogue
  overlay that corrects `devices` must restate `decode_mb` too (it replaces the list).
- **An out-of-memory retry halves the batch in use.** In 0.1.0 a recogniser that ran out of
  memory retried with 8 chunks at once (half of 16) whatever its batch was, so with
  `WHISPER_BATCH_SIZE=4` the retry decoded more than the first try. Now it halves the batch that
  ran out (4, then 2, then 1). No Whisper decode exceeds `WHISPER_BATCH_SIZE`, the batch the
  model pool reserves decode memory for; GigaAM likewise never exceeds `GIGAAM_BATCH_SIZE`.
  Nothing to do.
- **`cpu-server` daemon and realtime memory.** `speech-daemon` has `mem_limit: 10g` (was
  `2560m`), `WORKER_MEMORY_BUDGET_MB: "8600"`, `WHISPER_THREADS: "2"`, `TORCH_NUM_THREADS: "2"`,
  `WHISPER_BATCH_SIZE: "4"` and `cpus: 2` (was 1.5): enough for `whisper-small` with the VAD, the
  English aligner and pyannote. With the old limit the daemon registered no Whisper model larger
  than `whisper-base`. `speech-realtime` has `REALTIME_MEMORY_BUDGET_MB: "2300"` and
  `mem_limit: 3500m` (was `2000` and `2g`; `memswap_limit` follows) for `gigaam-v4-ctc`, and `TORCH_NUM_THREADS: "2"`. Size the
  limits to the models you run; a smaller server runs `whisper-base` with a budget of `3200` and
  `mem_limit: 5g`.
- **`TORCH_NUM_THREADS` applies to the whole process.** The daemon and the realtime worker apply it
  to torch at start, so the aligners and pyannote obey the container's CPU allowance, not only
  GigaAM. Set it to the container's `cpus` if you limit them. The images set `MPLCONFIGDIR=/tmp/matplotlib`,
  so a read-only models directory no longer logs a matplotlib cache warning (the container needs a
  writable `/tmp`, as the examples have).
- **A catalogue entry's `max_chunk_ms` now sets a model's chunk length.** `whisper-th-large-v3-combined`
  gets chunks of at most 20 s instead of 30 s, so it no longer drops the end of speech that fills
  a whole window. A job with language detection whose plan may route Thai to that model is cut
  into 20 s chunks whatever language it turns out to be, which costs some recognition time.
  Nothing to do; a deployment that sends Thai to `whisper-base` or `whisper-small` may set
  `max_chunk_ms: 20000` on them in the overlay ([Chunk length](operators/models.md#chunk-length)).

### Retention and the housekeeper

- **A new process, `specivo-speech housekeeper`**, delivers webhooks, deletes what has expired,
  runs the blob sweep and carries out tenant purges. Every compose example runs it by default
  (`housekeeper`, or `speech-housekeeper` in `cpu-server`; in `deploy/local` without a
  profile). Add one to your own deployment: the `api` image is enough, with the
  database settings, the blob store (the `blobs` volume with `BLOB_STORE=local`),
  `SPEECH_SECRET_KEY`, the `WEBHOOK_*` and `EGRESS_*` settings and a way out to the receivers.
  Without it jobs still run, but no webhook is delivered and nothing expires
  ([Retention and deletion](operators/retention.md)).
- **The daemons no longer deliver webhooks or sweep blobs.** `WEBHOOK_DELIVERY_ENABLED` and the
  `BLOB_SWEEP_*` settings are read by the housekeeper only. The daemons need no way out any
  more: the compose examples took the inference daemon off the `default` network (`deploy/local` and `gpu-vm` put it on a new internal
  network, `daemon_db`, with PostgreSQL; `cpu-server` puts it on the media worker's internal
  network, `MEDIA_DB_NETWORK`, instead of `db_net`: `POSTGRES_HOST` must name the database on
  that network, as for the media worker). With S3, give
  the daemons a network that reaches the store. Deliveries queued before the upgrade are sent by
  the housekeeper.
- **A new migration, `0004_retention`**, adds `purge_settled` to tenants, `expires_at` to jobs, `keep_after_use_secs` to
  files, `deleted_at` and `deleted_by` to transcripts, three columns to `deletion_receipts`
  (`transcript_ids`, `job_ids`, `counts`), the causes `expiry` and `purge`, and partial indexes
  on the expiry columns. It runs with `specivo-speech migrate` (or at the API's start).
  `specivo-speech migrate --to 0003_deletion_receipts` removes them again, together with the
  receipts of the new causes and the transcript tombstones (a job whose transcript was deleted
  then answers `409 transcript_unavailable` for it). The downgrade refuses while a tenant is
  being purged: let the housekeeper finish first.
- **Nothing stored before the upgrade expires on its own.** The migration leaves existing
  files, transcripts and jobs without an expiry (kept until deleted), and so do jobs queued
  before the upgrade for what they store. To expire them like new data, run the backfill once
  the upgraded services run. Rows already past their date are then deleted at the
  housekeeper's next sweep (within `HOUSEKEEPER_SWEEP_SECS`), so look first:

  1. Set the `RETENTION_*` settings (and the tenants' own periods) you want to keep.
  2. `specivo-speech retention backfill --dry-run` prints, per kind and tenant, how many rows
     would get a date, how many of those are past it already (`past due`: deleted at the next
     sweep), and the next date ahead. Nothing is changed.
  3. Read it. If `past due` is more than you want to lose, raise the periods (step 1) and run
     the dry run again, or back up the data first.
  4. `specivo-speech retention backfill` stores the dates. It is safe to run again: rows that
     have a date are never changed.
  5. If it listed open jobs, run it again once they have ended: what a job running during
     the backfill stores gets no date until then. Uploads and outputs stored from 0.2.0 on
     without a period, and jobs that stored theirs, are never dated by it.

  See [Retention and deletion](operators/retention.md#dating-data-from-before-020).
- **New defaults delete data.** After the upgrade, new uploads go 24 hours after their last job,
  outputs after 7 days, transcripts after 30 days, job records after 90 days, receipts after
  365 days. Set the `RETENTION_*` settings before the upgrade if you need longer
  ([Settings](operators/settings.md#retention)), or give single tenants longer periods with
  `specivo-speech tenants set NAME --transcript-days ...` up to the caps.
- **New settings:** `RETENTION_SOURCE_HOURS`, `RETENTION_SOURCE_MAX_HOURS`,
  `RETENTION_OUTPUT_DAYS`, `RETENTION_OUTPUT_MAX_DAYS`, `RETENTION_TRANSCRIPT_DAYS`,
  `RETENTION_TRANSCRIPT_MAX_DAYS`, `RETENTION_JOB_DAYS`, `RETENTION_JOB_MAX_DAYS`,
  `RETENTION_RECEIPT_DAYS`, `HOUSEKEEPER_SWEEP_SECS`, `HOUSEKEEPER_SWEEP_BATCH`,
  `HOUSEKEEPER_SWEEP_MAX_SECS`. Give the `RETENTION_*` settings the same values on the API and
  the housekeeper.
- **New in `/v1`:** `DELETE /v1/transcripts/{id}`; `410 transcript_expired` and
  `410 transcript_deleted` on `GET /v1/transcripts/{id}` and `GET /v1/jobs/{id}/transcript`;
  `ttl_seconds` on `POST /v1/files`; `retention.transcript_days` on transcriptions; `expires_at`
  on jobs (and filled in on files); `request.expiry` on jobs; receipt causes `expiry` and
  `purge` with `transcript_ids`, `job_ids`, `counts` and `expires_at`
  ([Retention](integrators/retention.md)).
- **New commands:** `specivo-speech tenants purge NAME --yes` deletes a tenant and all its data
  (except `usage_records`); `tenants set` takes `--source-hours`, `--output-days`,
  `--transcript-days` and `--job-days`, and `--max-priority` is now optional.
- **Versioned S3 buckets** keep deleted content as noncurrent versions. Use an unversioned
  bucket, or a lifecycle rule that expires noncurrent versions and aborts incomplete multipart
  uploads ([Retention and deletion](operators/retention.md#what-a-deletion-cannot-reach)).
- **Upgrade order:** stop the daemons, migrate, start the API, then the daemons and the
  housekeeper. `GET /v1/admin/status` lists the housekeeper among the workers.

### Webhooks

- **A new migration, `0002_webhooks`**, adds the tables `webhook_endpoints` and
  `webhook_deliveries`. It runs with `specivo-speech migrate` (or at the API's start) and changes
  no existing table; `specivo-speech migrate --to 0001_baseline` removes them again.
- **Set `SPEECH_SECRET_KEY`** (32 characters or more, `openssl rand -base64 48`) on the API and on
  the housekeeper, as a secret. Without it, webhooks are unavailable (`503 webhooks_unavailable`) and
  everything else works as before.
- **The housekeeper makes outbound HTTPS requests** to the endpoints tenants register (delivery runs only
  there; see [Retention and the housekeeper](#retention-and-the-housekeeper)). Allow egress to the internet
  on its network. Receivers on your own network need `EGRESS_ALLOW_CIDRS`
  ([Outbound requests](security/egress.md)).
- **A new scope, `webhooks`**, for keys that manage endpoints; `admin` keys have it already.
  Create keys for it with `specivo-speech keys create --scopes webhooks`.
- **Jobs that ended before the upgrade** have outbox events too (`job.succeeded` and
  `job.failed`, and `job.cancelled`, since 0.1.0). An endpoint receives only events from after
  its registration, so none of them is sent; the housekeeper marks them dispatched on its first
  passes and deletes them after `WEBHOOK_DELIVERIES_KEEP_DAYS`.

### Conversions

- **A new route, `POST /v1/conversions`**, queues conversion jobs (type `conversion`) in the
  `media` pool. Every daemon whose `WORKER_POOLS` includes `media` runs them; nothing to
  configure. Upgrade the media daemons together with the API: a 0.1.x media worker that claims
  a conversion job takes it for a transcription's prepare stage and hands it on, and the job
  then fails (`invalid_request`). Stop the 0.1.x workers before the 0.2.0 API takes conversions.
- **ffmpeg needs the `libopus` and `aac` encoders** (the `playback` and `playback-aac`
  presets). The Debian package in the images has both. With your own ffmpeg build, check
  `ffmpeg -hide_banner -encoders | grep -E 'libopus|aac'`; without them those presets fail with
  `unsupported_input`.
- **The sandbox grants one more right**, only to the `playback-aac` conversion: the tool may
  read back the M4A file it wrote (to move the index to the front). No other run changes
  ([The media sandbox](security/media-sandbox.md)).
- **Usage records** of kind `conversion` are written per succeeded job (no migration).
- **`DELETE /v1/jobs/{id}`** now also deletes a conversion's output files, and answers `409
  file_in_use` while another queued or running job reads one of them.
- **A new setting, `MEDIA_MAX_OUTPUT_BYTES`** (default 4 GiB): all outputs of one conversion
  job together. The default needs no action; raise it if you archive long multi-channel
  recordings ([Settings](operators/settings.md#media)).
- **An ffmpeg run that hits its output size limit** and reports "File too large" now fails
  with `media_limit_exceeded` instead of `unsupported_input`, in the prepare stage of a
  transcription too.
- No schema change.

### Edits and deletion

- **A new migration, `0003_deletion_receipts`**, adds the table `deletion_receipts`. It runs with
  `specivo-speech migrate` (or at the API's start). It changes no existing table, but clears
  `filename`, `client_ref`, `metadata` and `sha256` of files deleted before the upgrade, as
  every deletion does from now on. `specivo-speech migrate --to 0002_webhooks` removes the table
  again (and the receipts with it); the cleared values stay cleared.
- **A new route, `POST /v1/edits`**, queues edit jobs (type `edit`) in the `media` pool, and
  `GET /v1/deletion-receipts/{id}` reads receipts. Upgrade the media daemons together with the
  API, as for conversions: a 0.1.x media worker hands an edit job on as a transcription and it
  then fails (`invalid_request`). No new setting.
- **`MEDIA_MAX_OUTPUT_BYTES` also caps an edit's decoded audio** (raw PCM in the scratch
  directory: about 4.2 GB for 6 hours of stereo to `playback`, 8.3 GB to `archive` at 48 kHz).
  Give the media worker's scratch volume that much room, or keep the default and long archive
  edits fail with `media_limit_exceeded` ([Settings](operators/settings.md#media)).
- **Deleting a file now deletes what holds its audio:** `DELETE /v1/files/{id}` also deletes the
  file's conversions (`role: converted`), and theirs, as a recognition copy always was. A
  client that keeps a conversion and deletes its source loses the conversion now: ask for
  `retention.source: delete_on_success` on the conversion instead, which deletes the source and
  its recognition audio and never a conversion.
- **Deleted files become tombstones without `filename`, `client_ref`, `metadata` and `sha256`.**
- **Every deletion writes a receipt**, and the `204` of `DELETE /v1/files/{id}` and
  `DELETE /v1/jobs/{id}` carries a `Deletion-Receipt` header. The API answers a file delete after
  the content was removed.
- **Usage records** of kind `edit` are written per succeeded job.
- **The time map** of a conversion gains `output_file_id`; its JSON Schema is checked in as
  `schemas/speech-time-map-1.json`.

### Languages

- **`language: auto` detects in a stage of its own** and then routes the detected language to its
  own recogniser, so an `auto` job may now run a model of one language (a Thai or Russian model
  when it is installed) where 0.1.0 ran the multilingual model. Pin `models.recognition` to keep
  one model. Jobs queued before the upgrade run as planned then (detection inside the
  recogniser).
- **`language: auto` without a recogniser that detects the language** now runs the one installed
  language; otherwise it is still refused with `422 unsupported_language`, now with
  `details.reason: detection_unavailable`.
- **Upgrade every inference worker together with the API.** A 0.1.x worker that claims a job
  planned by 0.2.0 ignores the new `language_id` stage and the per-language routes and runs the
  whole file with one recogniser. Stop the 0.1.x workers before the 0.2.0 API takes jobs.
- **Chunks and punctuation follow every recogniser a job may route to.** With detection, a job
  is cut for the shortest window among them (GigaAM: 25 s instead of Whisper's 30 s when both
  are installed), and punctuation counts as done by the recogniser only when all of them
  punctuate (all built-in recognisers do).
- **Jobs in flight redo their stages** after the upgrade (their checkpoint keys changed); no
  data is lost. A change of a `LANGUAGE_*` setting likewise runs a job's detection again.
- **New settings** with defaults that need no action: `LANGUAGE_UNCERTAIN_SHARE`,
  `LANGUAGE_MIXED_SHARE`, `LANGUAGE_MIN_RUN_MS`, `LANGUAGE_MIN_CONFIDENCE`, `LANGUAGE_ISLAND_MS`,
  `LANGUAGE_ISLAND_CONFIDENCE`, `MAX_LANGUAGES` ([Settings](operators/settings.md)).
- No schema change and no data to convert.

### Realtime recognition

- **`POST /v1/recognize` replaces `POST /api/v1/recognize`.** The new route is part of `/v1` and
  its OpenAPI document, with the `/v1` key check and error body (`retryable`, `details`,
  `insufficient_scope` for a missing scope, `internal_error`, `model_unavailable` and
  `unsupported_language` where 0.1.0 answered `invalid_params`, unknown query parameters
  refused). The realtime worker still serves it: route `/v1/recognize` at your reverse proxy to
  the realtime worker, the rest of `/v1` to the API.
- **The 0.1.0 routes are deprecated, not removed.** `POST /api/v1/recognize`,
  `GET /api/v1/recognize/health` and `GET /api/v1/recognize/status` keep their 0.1.0 answers
  (body, codes, ignored unknown query parameters) and add a `Deprecation` header and a `Link` to
  the successor. They are removed in 0.3.0; move clients to `/v1/recognize` before then
  ([Upgrading to 0.3.0](#the-010-realtime-routes-are-removed)).
- **Health check:** point the realtime worker's probe at `GET /readyz` (every pinned model warm
  and the database answering) instead of `GET /api/v1/recognize/health`. The `cpu-server`
  example does. `GET /healthz` answers as soon as the process runs.
- **Several pinned models:** `REALTIME_MODELS` (comma-separated) replaces `REALTIME_MODEL`, which
  still works when `REALTIME_MODELS` is empty. Requests pick a model with `model`, or by
  `language`. `whisper-base` and `whisper-small` may now be pinned (they need the default `cpu`
  image, or the `cuda` image; not a `cpu` image built with `CPU_ENGINE_EXTRA=gigaam`). Install every pinned model
  first. New settings: `REALTIME_MEMORY_BUDGET_MB`, `REALTIME_GPU_MEMORY_BUDGET_MB`,
  `REALTIME_COMPUTE_TYPE` ([Settings](operators/settings.md#realtime-worker)); the defaults need
  no action.
- **Behind a proxy:** give the realtime worker the same `FORWARDED_ALLOW_IPS` as the API (the
  proxy's address), or keys with `allowed_cidrs` are checked against the proxy's address.
- **Legacy status:** `GET /api/v1/recognize/status` shows `waiting`, `idle_secs` and
  `load_error` only to a key with the `operator` scope.
- **Usage records:** each answered recognize call now writes one row to `usage_records` (`kind`
  `recognize`); the table exists since 0.1.0, so there is no migration. The realtime worker's
  database role needs `INSERT` on `usage_records`, which the data-rights role of
  [Production](operators/production.md) already has. A call answered `504 deadline_exceeded`
  writes one too, once the model has finished it.
- **A saturated database pool is 503, not 500.** When no database connection is free within the
  pool's wait, the API and the realtime worker answer `503 busy` with `Retry-After: 5` and log
  `No free database connection (request <id>)`. Clients that retry on 503 need no change.
- **IPv4 clients of a dual-stack listener** (`::ffff:a.b.c.d`) are now matched against a key's
  IPv4 `allowed_cidrs`; before, they were refused. In turn, an IPv6 network such as `::/0` no
  longer matches them: a key meant for every client needs `0.0.0.0/0` as well as `::/0` (or no
  `allowed_cidrs` at all).

## Upgrading to 0.1.0

0.1.0 is the first release. There is nothing to upgrade from: install it fresh.

1. **Start with an empty database.** The schema is one Alembic revision, `0001_baseline`, which
   the first `specivo-speech migrate` (or the API's start) creates. No data of an earlier
   private service, or of a build made before the release, is converted. A database created by
   a pre-release build fails or drifts: drop it and start over.
2. **Start with an empty blob store** and an empty models directory.
3. **Create the models directory**, owned by uid 10005 (or root) and not writable by group or
   others, then install models with `specivo-speech models install`
   ([Models](operators/models.md)). Add `--accept-licence MODEL_ID` for models whose weights are
   non-commercial or have no clear licence.
4. **Make the catalogue overlay directory**, if you use one, operator-only in the same way:

    ```sh
    sudo chown -R 10005:10005 DIR   # or root:root
    sudo chmod -R go-w DIR
    ```

5. **Create tenants and keys** with `specivo-speech tenants` and `specivo-speech keys`, and an
   operator key with `keys create --operator` for anything that reads `/v1/admin/status`. There
   is no shared key in `.env`.
6. **Check the kernel** of the hosts that run the media worker or the realtime worker: Linux 6.7
   or later with Landlock, or set `MEDIA_SANDBOX=best_effort` knowingly
   ([Installation](operators/installation.md#kernel)).

Settings that earlier private builds read are ignored now; the list is on
[Settings](operators/settings.md#removed-settings).

## What's next

- [Installation](operators/installation.md)
- [Deployment profiles](operators/deployment-profiles.md)

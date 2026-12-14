# AGENTS.md: Specivo Speech

Guide for coding agents and contributors working in this repository.

Self-hosted speech-to-text HTTP service: batch transcription of audio and video files
(a daemon that claims jobs from PostgreSQL) and realtime recognition of short phrases
(a separate worker with several pinned models, `POST /v1/recognize`). Package `specivo_speech`, command
`specivo-speech`. Status: early; the code is being restructured step by step.

## Layout

`src/specivo_speech/`: `api/` (FastAPI app, routers, Pydantic schemas), `core/` (settings,
key helpers, ids, `TenantContext`, errors), `store/` (tables, engines, repositories,
tenant guard, Alembic migrations), `blob/` (the blob store: key layout, local directory,
S3, orphan sweep), `queue/` (claims, leases, heartbeats, hand-back,
lease recovery, failures and backoff, wake-ups),
`registry/` (the model catalogue: YAML files in `registry/models/` plus the
deployment overlay; what is installed; `models install` and `verify`), `stages/` (stage
protocols, their shared types and errors, the checkpoint codec), `pipeline/` (the stage
runner: plans, stage records, retries in place, checkpoints through a journal; the
planner, `pipeline/planner.py`, which picks each stage's model at submit; the chunk
planner after voice activity; `languages`, the language decision after identification;
`assemble`, chunk results into one timeline), `engines/`
(one stage adapter per module: `silero` voice activity, `whisper` and `gigaam_asr`
recognition, `align`, `diarize`; `pool.py`, the model pool, makes and loads them by
catalogue entry and keeps them loaded within the worker's memory budget; `remote/`, the
remote engines: the adapter contract and the generic `remote-audio-transcriptions` adapter),
`media/`, `transcript/`, `realtime/` (the recognize worker: `pinned` models loaded through the
model pool, `routing` by request, one `RecognizeService` per model behind a `gate` (fair
between tenants; one shared gate with `REALTIME_SHARED_GATE`), `usage` records, `status`; it
serves only `/v1/recognize`, `/v1/recognize/status` and the probes since the 0.1.0
`/api/v1/recognize*` routes went in 0.3.0), `webhooks/`
(outbound calls: `signing` Standard Webhooks signatures and sealed
secrets, `dispatch` the housekeeper's loop from the outbox to the receivers), `net/` (`egress`
the address checks and the checked requests every outbound call goes through,
`vendor_credentials` the endpoint rules and sealing of remote engines' credentials), `urlfetch/` (fetch by URL: `download` the checked
GET with redirects re-checked, size and time limits; `sealing` the stored URL), `housekeeper/` (the
housekeeper process: `retention` sweep, tenant `purge`, the blob sweep, webhook delivery and the
`url_fetch` loop), `local/` (the single-user local profile: all of it in one process), `workers/` (batch daemon; `workers/inference.py`
runs a job's stages), `cli/`. Tests in
`tests/` run against a real PostgreSQL with the ML libraries mocked.

Rules:

- **Settings:** every environment variable is read in `core/settings.py` (with its parts
  `core/settings_base.py`, `core/settings_limits.py`, `core/settings_observability.py`, `core/settings_security.py`, `core/settings_webhooks.py`, `core/settings_fetch.py`, `core/settings_remote.py`, `core/settings_pools.py` and `core/settings_database.py`) and nowhere else. Secrets are `SecretStr` fields, so no settings `repr()` shows them; database
  connections use `database_url` (built with `URL.create` from `DATABASE_URL`, which never
  holds credentials, plus `DATABASE_USER` and the password; one driver, psycopg 3, for the
  sync and the async engine), never a hand-formatted connection string. A
  `DATABASE_PASSWORD_FILE` is read again for every new connection (`store/engine.py`). Every
  `SecretStr` setting has a `<NAME>_FILE` twin read through `core/secret_files.py` (a test
  checks it).
- **Keys:** a key belongs to one tenant; its scopes (`recognize`, `read`, `batch`,
  `webhooks`, `admin`) never reach beyond that tenant. Deployment-wide views (`/v1/admin/status`) need
  the `operator` scope, granted only by `keys create --operator` (never by `--scopes`,
  never implied by `admin`).
- **API:** the HTTP API is `/v1` (`api/v1/`), its contract the checked-in
  `schemas/openapi-v1.json` (`make openapi`; a test fails when it is stale). Routes
  declare scope, errors and query handling through `routers/_contract.route()`; logic
  lives in `api/v1/services/`. Requests refuse unknown fields and query parameters
  (`RequestModel`); responses are open (`ResponseModel`), and enumerations that grow are
  strings with `x-known-values` (the enum policy in the document's description). Every
  error is the one `ErrorBody`, raised as `ApiError`. Creates take an `Idempotency-Key`
  (`api/v1/idempotency.py`). Only fields, endpoints and values are added inside `/v1`;
  `make openapi-compat` (also the last step of `make lint`) checks that against the last release tag.
- **Command:** each `specivo-speech` subcommand has its own argparse parser; `--help`
  must not start a process or connect to the database.
- **Store:** SQLAlchemy Core, no ORM. `store/tables.py` is the schema (the outbound tables in
  `store/tables_outbound.py`, the shared `MetaData` in `store/tables_base.py`, both re-exported
  by `store/tables.py`: import tables from there); only the
  repositories in `store/repos/` touch the tables. A repository function is a plain sync
  function on a `Connection`; the caller owns the transaction (`store.engine.begin()` in
  the daemon and the commands, `abegin()` plus `conn.run_sync(...)` in the API; `aread()`,
  autocommit, only for a single read that needs no transaction, never for a write). Every
  public repository function is marked `@tenant_scoped` (takes `(conn, tenant:
  TenantContext, ...)` and filters every tenant table on `tenant_id`) or `@cross_tenant`
  (deliberate, e.g. authentication and the claim). The tenant guard (`store/guard.py`)
  checks every statement in tests: a tenant table without a `tenant_id = <context
  tenant>` conjunct (also the extra FROM tables of an UPDATE or DELETE, and `tenants`
  by its `id`), an insert for another tenant, an UPDATE that sets `tenant_id`, or raw
  SQL inside a repository fails. `begin(tenant)` / `abegin(tenant)` bind the
  transaction to one tenant: a `@tenant_scoped` call for another tenant inside it
  raises, in production too, so a unit of work never mixes tenants.
  References between tenant tables are composite foreign keys `(tenant_id, x_id)`. Ids
  are UUID v7 from `core.ids.new_id()`; timestamps are `UTCDateTime` and SQL compares
  them with `store.types.utcnow()` / `utc_after()`. The same repositories run on PostgreSQL
  and on SQLite (the single-user local profile): no PostgreSQL-only types in the tables, no
  raw SQL, and what differs between the two lives in `store/sqlite.py` (connections,
  `BEGIN IMMEDIATE`, the migration runner), `store/types.py` (expressions compiled per
  dialect), `store/errors.py` (which constraint failed) and `repos/_rows.py` (upserts), not
  in branches in the repositories. A second transaction opened inside the first waits for its
  write lock on SQLite: never nest them. A server process refuses a `sqlite:` URL
  (`settings_database.accept_sqlite`). SQLite starts at revision `0011_remote_engines` from
  the frozen `store/alembic/sqlite_0011.sql` (never edit it); later revisions run on both, so
  alter tables with `op.batch_alter_table`. Never index a
  column that changes on every heartbeat (lease, heartbeat, `updated_at`, progress).
- **Local profile:** `specivo-speech local` (`local/`) composes the API app, recognize, two
  workers and the housekeeper as threads of one process on SQLite; it adds no behaviour of its
  own. `core/settings_local.py` turns the data directory into settings before any is read: what
  has no use in it is switched off there, not by asking "is this local?" elsewhere. So the
  processes' parts must stay usable inside another process: no signal handlers, `os._exit` or
  engine disposal in `daemon_main.serve` and `housekeeper.serve`, no state per process they do
  not share safely. Recognize uses the batch worker's `ModelPool` as a guest (`pool.using`):
  a guest never unloads a model of the running job, and an adapter with an in-memory entry point
  holds its `engines.turns.FairLock` around each single model call. The key files are never
  printed or logged; the lock on the data directory is what allows `recovery.take_over`. An old
  lease does not mean a dead worker there (the computer slept): the sweep spares the jobs in
  `recovery.IN_HAND`. `.env` is the data directory's, never the working directory's.
- **Request bodies:** FastAPI reads a JSON body whole before the key check, so
  `api.upload_limits.JsonBodyLimit` caps every path at `MAX_JSON_BODY`. A route that takes more
  limits its body itself and is listed in `api.main.OWN_BODY_LIMITS`.
- **Queue:** jobs are rows of `jobs`, claimed with `FOR UPDATE SKIP LOCKED` by the
  workers of the job's `pool`. Every worker write is conditional on `claimed_by`. Back
  to `queued` only by: a transient failure (`attempts + 1`, `run_after` = backoff with
  jitter), a hand-back on SIGTERM (`handbacks + 1`, nothing spent), or lease recovery
  (`lease_losses + 1`; `worker_crashed` at `MAX_LEASE_LOSSES`). A job whose
  `cancel_requested` is set ends `cancelled` instead on each of these (a retry clears
  the flag); a running one learns of it from its heartbeat and stops at its next
  `stop.check()`. Whatever makes a job
  claimable now calls `store.notify.wake()` in the same transaction (NOTIFY on PostgreSQL,
  a condition inside the process on SQLite; `queue/wakeup.py` picks the waiter); a final failure
  writes the `job.failed` outbox event in its transaction. The job runs in a thread
  watched by `workers/supervisor.py`; it checks `stop.check()` before each slow step.
  Never index lease or heartbeat columns; sweeps find expired leases through
  `ix_jobs_running`.
  The claim (`store/repos/claiming.py`) orders by effective priority (ageing,
  `PRIORITY_AGING_MINUTES`), then `run_after`, then id, and skips jobs of a tenant at its
  running limit per pool; every filter is per row (correlated `EXISTS`), so each read keeps
  the index-ordered plan of `ix_jobs_claim` (`Limit -> LockRows -> Index Scan`). In the
  `media` pool tenants take turns (`claiming.Turns`, `CLAIM_TENANT_TURNS`): a tenant the
  worker served recently yields to another tenant's job of the same effective priority.
  Suspending a tenant parks its queued jobs (`jobs.parked_at`, `store/repos/parking.py`: not in
  `ix_jobs_claim`), activating it returns them with `run_after` moved on by the time parked; nothing else sets
  `parked_at`, and the claim's own check of the tenant's status stays for jobs a worker gives back.
- **Limits:** tenant quotas live in `tenants.quotas` (names and defaults in
  `core/quotas.py`; a tenant's own value wins over the `TENANT_*` setting; 0 is no
  limit). Request rate limits and the throttle of failed key lookups are in-process token
  buckets (`api/rate_limit.py`), per process by contract (never shared), applied by the key check
  (`api/v1/security.py`), which leaves the `RateLimit` headers for `api/v1/http.py`. The exception is
  the webhook `test` and `redeliver` limit, which holds for the deployment: one row per tenant
  (`store/repos/webhook_sends.py`), taken in the transaction that queues the delivery, so a 4xx rolls
  it back (`api/v1/services/webhook_sends.py`). Only a refusal
  may skip the key lookup (`RefusedKeys`: by the whole key's hash, never its prefix). Admission
  control and the audio and storage quotas run in the inserting transaction with the tenant's row locked
  (`api/v1/services/admission.py`); a new create calls `admission.admit` before
  `jobs.create`, and one whose job writes stored files also stores what
  `admission.reserve_output` answers for its estimate (`services/reservations.py`, from the probe or
  the file's header: `core/audio_header.py`) as `reserved_bytes`; its worker passes
  `workers/output_room.py` to the media tools, which estimates again from the probe. The reservation
  is the open job's row, never a counter. Recognize calls in flight are rows of `recognize_calls`
  with an expiry (`realtime/quota.py`), reserved under a transaction-scoped advisory lock per tenant. Compare periods on the
  database's clock (`store/repos/clock.py`).
- **Blobs:** uploads and transcripts live in the blob store (`blob/`), never in paths
  the code builds. `blob/keys.py` is the only place keys are made (`t/<tenant_id>/...`,
  ids only, never a client file name). The interface is synchronous; the API calls it
  only through `api.blobs.blob_io` (a thread pool of its own, `BLOB_IO_THREADS`; also
  for parsing or rendering a stored transcript), never on the event loop or in the
  default pool. Transcripts are stored as zstd-compressed canonical JSON
  (`transcript/storage.py`, `transcripts/<id>.json.zst`); the format's models are
  `transcript/v1.py`, its JSON Schema `schemas/speech-transcript-1.json` (`make
  transcript-schema`; `make lint` fails when it is stale), the exports
  `transcript/export.py`. Views and exports are rendered within the per-tenant render
  slots (`TRANSCRIPT_RENDERS_PER_TENANT`) and cached (`TRANSCRIPT_RENDER_CACHE_MB`).
  Upload requests pass `api/upload_limits.py` (matched on the route path, also
  under `ROOT_PATH`: size before the body is read, `MAX_CONCURRENT_UPLOADS`, a minimum
  rate), then the per-tenant slots (`MAX_CONCURRENT_UPLOADS_PER_TENANT`) and the form
  reader's own size cap. The API and the workers use
  `store.for_tenant(tenant)`, which refuses keys of another tenant; only the sweep
  lists across tenants. A blob is stored before its row is committed; the row is the
  truth, and the sweep (`blob/sweep.py`, a housekeeper thread; one housekeeper per
  interval by a run lease, `store/leases.py`; bounded in items and
  time) deletes blobs without a row after `BLOB_ORPHAN_GRACE_SECS`. A worker that needs
  a file for ffmpeg or an engine uses `materialise(key, stop.check)`: a copy for S3 in
  the daemon's own `<SCRATCH_DIR>/<worker id>/`, removed on every way out of the
  block; a daemon killed meanwhile leaves it, and the next daemon start removes the
  directories of workers that no longer run (`blob/scratch.py`). The media worker's room check
  (`media/room.py`, one for every media step) is per daemon, not a reservation: each media daemon gets a scratch volume
  of its own (decided in 0.3.0; the compose examples give each its own volume), and
  `SCRATCH_DIR` is never shared between media daemons. Only
  `blob/local.py` touches blob files on disk and only `blob/s3.py` imports boto3 (the
  optional extra `s3`, installed in every image). Both stores pass the same contract
  tests (`tests/test_blob_contract.py`).
- **Migrations:** Alembic, revisions in `store/alembic/versions/`, run by `specivo-speech
  migrate` (`--status`, `--to REV`; over `MIGRATION_DATABASE_URL` when set) or at process
  start (`MIGRATE_ON_START`, a transaction-level advisory lock; with it off, start-up refuses
  an old schema and needs no DDL rights). A
  multi-tenant deployment migrates as a separate step with the owner role and runs the
  services with `MIGRATE_ON_START=false` and a role with data rights only. The baseline
  is self-contained: frozen column types and every constraint named in full (`op.f`),
  nothing imported from `store.types` or `store.tables`; so is every later revision.
  0.1.0 is published: `0001_baseline` and every revision a release shipped are never
  edited. Every schema change is a new revision (`0002_webhooks`, ...) with a working
  downgrade, written by hand next to the change in `store/tables.py`;
  `tests/test_store_migrations.py` compares the catalog both produce and runs each
  revision's upgrade and downgrade.
- **Imports:** checked by import-linter (`[tool.importlinter]` in `pyproject.toml`):
  `transcript` imports nothing from `store` or `api`; `registry` imports only `core`;
  `engines` import only `core`,
  `registry` and `stages` (and `engines.remote` the egress checks of `net.egress`); `net`
  (outbound calls: `net.egress`, `net.vendor_credentials`) imports only `core`; `stages` imports only `core` and `registry`; `pipeline`
  imports only `core`, `registry` and `stages` (the worker gives the runner a journal
  for the store and the blobs); `api` never imports an engine; `store` imports only `core`; `api`,
  `realtime`, `workers` and `cli` never import `store.tables` (repositories only);
  `queue` imports no worker, engine or api module; `blob` imports only `core` and
  `store`; nothing but `blob` imports boto3 or botocore;
  `core` imports nothing else of the package; `media` imports only `core`; `webhooks` imports no engine, worker, media tool, queue,
  blob, API route or FastAPI.
- **Stages:** an inference job runs as adapter stages (`vad`, `language_id`,
  `recognition`, `alignment`, `diarization`, `punctuation`) through
  `pipeline.runner.Runner`. Adapters implement `stages.protocols`, take and return only
  `stages.types` (integer milliseconds on the prepared audio), call `ctx.check()`
  between batches, raise `TransientStageError` (retried in place), `PermanentStageError`
  (fails the job with its code) or anything else (the job's own retry decides), and
  never touch the database, the network for downloads, or logs with text. The runner
  records every stage in `jobs.stages`, writes each finished stage's output as a
  checkpoint (`blob.keys.work`), and a later attempt of the same job restores it;
  checkpoints end with the job.
- **Models:** every model is an entry of the catalogue (`registry/catalogue.py`; the
  YAML files in `registry/models/`, one per family, plus a deployment overlay in
  `MODELS_OVERLAY_DIR`): its kind (the stage it serves), adapter, languages (listed, never
  a wildcard), tier, capabilities, devices with memory, licence, and artifacts pinned to
  a hub commit or URLs with each file's size and sha256. Ids carry the model's version
  (a hub model named after its repository is versioned by its pinned commit); new
  weights mean a new id, never an alias. Pin a new entry from the hub API (commit
  and sha256s), never invent one. The licence's `use` class (`commercial`, `non_commercial`,
  `unknown`) is derived from the weights' SPDX id (`catalogue.licence_use`); `models install`
  installs `non_commercial` and `unknown` models only with `--accept-licence <id>`, the manifest
  records it, and a model installed without it is `unaccepted` (not loaded). Weights that
  may not be shipped are never in the repository; `MODELS.md` carries the attributions.
- **Routing:** `pipeline/planner.py` decides at submit which model runs each stage
  (pins, language coverage, `ROUTING_RULES`, the built-in order) against the models
  every live worker of one inference pool registered as loadable (`workers.installed`; any of
  them may claim the job, so a model only some have is not routed to); one worker runs all
  stages, so `pipeline/pool_choice.py` plans the request per pool of `INFERENCE_POOLS` and the
  best match (pin or rule, tier, local before remote, fewer missing `preferred` stages, pool
  order) is the plan's `pool` (`core.pools.planned`; `core/pools.py` holds the names); a request
  only a pool without live workers could run is 503 `not_ready`; what cannot run is a
  422 then (`unsupported_language`, `language_detection_unavailable`, `model_unavailable`,
  `alignment_unavailable`, `diarization_unavailable`), never a failure in the queue. A
  detected language is routed on its own: the plan holds the detector (`language_id`) and a
  recogniser per language (`recognition.models`). The coverage table is
  `registry/coverage.py` (capabilities and the generated `docs/operators/language-coverage.md`,
  `make coverage-doc`). The plan is stored on the
  job (`jobs.plan`) and the worker runs it as it is. `GET /v1/capabilities` shows the
  same snapshot (`api/v1/services/capabilities.py`).
- **Models directory:** every model weight and library cache lives in one directory,
  `MODELS_DIR` (native default `~/.local/share/specivo-speech/models` or
  `$XDG_DATA_HOME/specivo-speech/models`; `/models` in the images, a host directory
  bind-mounted from `MODELS_HOST_DIR` in compose), never in `~/.cache` or an image. A
  model lives in `MODELS_DIR/<id>/` with its manifest (`installed.json`), written by
  `specivo-speech models install` (download, sha256 check, CTranslate2 conversion when
  the catalogue says so, one rename into place); `models verify` re-hashes. Only that
  command writes; workers read (`MODELS_READ_ONLY=true` by default, a `:ro` mount), never
  download, and load from `registry.installed.require()`, so a model that is not
  installed fails with `ModelNotInstalled` naming the install command.
  `core.models_dir.prepare()` checks the directory and sets the libraries' cache
  variables (`HF_HOME`, `HF_HUB_CACHE`, `TORCH_HOME`, `XDG_CACHE_HOME`, `NLTK_DATA`, ...);
  the inference daemon, the realtime worker and `models` call it before any ML import.
  `prepare()` and the catalogue's overlay loader refuse a directory that anyone but the
  operator can change (`core/operator_only.py`: owner the service's account or root, no
  group or other write, no symbolic link out of it, the parents too).
  NLTK's `punkt_tab` is installed with an aligner (`models_dir.ensure_punkt(download=True)`)
  and only looked up by workers. `make dev-up` creates `deploy/local/models` (on Linux
  owned by uid 10005). `tests/test_models_dir_escape.py` checks that loading writes
  nothing elsewhere and downloads nothing.
- **Webhooks:** every outbound request goes through `net.egress.post` after
  `egress.check` (https only, every resolved address public or in the tenant's allowance:
  `EGRESS_ALLOW_CIDRS` narrowed by its own `tenants.policy` list, `EgressPolicy.for_tenant`,
  which never widens it; metadata addresses always refused, connect to the checked address, no redirects, one
  deadline, a bounded answer). Endpoint secrets are sealed with `core.secrets.SecretBox`
  (key from `SPEECH_SECRET_KEY`), shown once at create or rotation, never logged or
  returned again. Payloads carry ids and statuses, never transcript text. Event names, payloads
  and bodies come from `core/webhook_events.py` only (its bytes are fixed by
  `tests/test_webhook_event_bytes.py`). A job's end
  writes its outbox event in the same transaction, and so does every deletion through
  `deletions` (`file.deleted`, `transcript.deleted`, `job.deleted`); the housekeeper's `Dispatcher` fans
  events out to `webhook_deliveries` (to the job's own endpoint, else the tenant's default,
  else every subscribed one: `webhook_endpoints.targets`) and sends them with leases, like
  the job queue, for active tenants only: a suspended tenant's wait uncounted, a deleting one's
  go with it. The daemons make no outbound requests, except the inference daemon's calls
  to remote engines (below), only when `REMOTE_ENGINES_ENABLED` is on.
- **Fetch by URL:** `POST /v1/files` with JSON `{"url": ...}` (`api/v1/services/url_fetch.py`)
  checks syntax and the allow-list (`core/url_prefixes.py`: a deployment prefix of
  `URL_FETCH_PREFIXES` and a tenant prefix of `tenants.policy["url_fetch_prefixes"]`), never
  connects, and stores a `pending` file with its `url_fetches` row (the URL sealed like a webhook
  secret). Only the housekeeper fetches (`housekeeper/url_fetch.py` through `urlfetch.download`,
  which uses `net.egress.connected`: the same address checks, with the fetch's own
  `URL_FETCH_ALLOW_CIDRS` and `URL_FETCH_ALLOW_HTTP_LOOPBACK`, never the webhooks' allowances);
  redirects are re-checked against both lists and the egress rules. The claim counts an attempt
  (`url_fetches.claim_due`, as for webhook deliveries), so a crash or a stop uses one up; a row due
  again with none left is closed by `close_spent`. Attempts can overlap when the blob store stalls:
  each writes under its own key (`blob.keys.file_content` with the lease's token), the file's row
  takes the winner's, and an attempt removes only its own. A deletion closes the
  file's fetch in its transaction (URL cleared); the retention sweep fails fetches pending
  longer than `URL_FETCH_MAX_AGE_SECS`. No page parsing, playlists or site extractors, ever.
- **Remote engines** (added in 0.4.0): a remote model is a catalogue entry with `location:
  remote`, a `vendor` key and a `remote-...` adapter (`engines/remote/`; no built-in entries,
  operators add them in the overlay). Audio leaves only when all four levels of
  `core/remote_policy.py` allow it, each only narrowing: the deployment
  (`REMOTE_ENGINES_ENABLED`, default off), the tenant (`tenants.policy["remote_vendors"]`, and
  `remote_regions`), the key (`api_keys.remote_allowed`, default false) and the request
  (`processing`, `any` or `local`); and a usable vendor credential exists. Where audio goes
  is operator data: the entry's `options.endpoints` (`{url, region}`); a tenant's own
  credential (only with `tenants.policy["remote_own_credentials"]`, and created only by a key
  with `remote_allowed`) picks a listed endpoint and the region checked is the listed one
  (`remote_policy.target_of`), never one a tenant declares. The API narrows the snapshot per
  request before the planner (`api/v1/services/remote.py`; a refused pin is 422
  `policy_forbids_remote`) and freezes the key's permission and, per vendor of the plan, the
  credential (scope, id, endpoint) in the job's request (`remote_policy.grant`; the API never
  shows it). The worker looks only in that scope and for that endpoint, never at the other
  credential (`remote_unavailable` when it is gone; a rotated key of the same endpoint is fine for
  a job that has not opened it). It (`workers/remote_job.py`) opens a remote route on first use and checks the policy again
  (`check_now`: the same levels in the API's order, the key's row, the credential, the region)
  then, before each stage run sends (`Dispatches.dispatching`) and every few chunks
  (`Dispatches.recheck`); a change, a replaced credential included, stops it. Credentials
  (`vendor_credentials` per tenant, `deployment_vendor_credentials`) are sealed with their own
  derived key (`core.secrets.VENDOR_CREDENTIALS`), bound to owner, vendor and endpoint,
  their secrets write-only, never in a job row, log, error, audit detail or response; only the worker's
  role reads the sealed column. A tenant's endpoint reaches public addresses only, a
  deployment's may use `REMOTE_ENGINES_ALLOW_CIDRS`. Every call goes through
  `net.egress.request`. Each dispatch writes an audit row (`remote.dispatched`) before the
  first audio leaves and a usage record per call that sent audio (`remote_call`: vendor,
  cost, request id; `call_failed` for one that failed after sending); `/v1/usage` leaves
  their audio out unless grouped by kind; the transcript's stage says `location: remote`,
  the vendor and the region. A remote adapter sends only the prepared audio (FLAC per chunk)
  and the chunk's language, never ids, names or metadata, and bounds what it reads (finite
  JSON, billed time and cost capped).
- **Database roles and the audit log:** each process connects as its own role
  (`store/roles.py`: `MATRIX`, every right of every role; `specivo-speech roles grant`;
  `migrate` grants again after an upgrade). A new query that needs a right a role lacks fails
  its test (`tests/role_guard.py`, installed on every test engine; it attributes a statement to
  a process by the calling module, `process_of`): add the right to `MATRIX` only when the
  process really needs it, and a new table gets its rows in `MATRIX`. Audited changes write
  `store.repos.audit.record` in the change's transaction (the API through
  `api/v1/services/audit_trail.py`); details are ids, counts and setting names from the
  action's allow-list, never content. Inserts into `audit_log` stay `inline()` (no RETURNING:
  the service roles may not read it). The actor kinds are in `core/audit_actors.py`; PostgreSQL
  refuses `cli` from any role but the schema owner. Rows go only through the owner's
  `audit_log_expire`, change only through `audit_log_clear_addresses` (a purge), and the media
  worker writes only through `audit_media_tool_killed`: such functions are `SECURITY DEFINER` with a
  fixed `search_path`, listed in `roles.EXECUTE`, and the repository does the same steps on SQLite.
- **Media tools:** ffmpeg and ffprobe run only through `media.runner.run_media_tool`
  (argument templates with slots, no shell, whitelists of protocols, containers and
  codecs, paths only inside the job's scratch directory, limits on wall time, CPU,
  memory, output and stderr, a scrubbed environment, the process group killed on
  every way out; on Linux under Landlock and the launcher's seccomp filter: no socket, no new
  process). Only `-version`, `-encoders` and `-muxers` run without an input (`runner.INFO_QUERIES`); a
  media daemon lists the presets' and custom formats' encoders and missing muxers at start (`media/encoders.py`,
  `workers.encoders`). What may be written is `core/output_formats.py` (a new codec, rate or bit rate needs its guard
  measured) and `media/outputs.py`; nothing of a request reaches a command but values from those tables.
  No other module starts a process (`tests/test_media_runner.py` checks the source).
- **A recording's times** are the same in a transcript, a conversion and an edit: one rule
  for gaps, jitter and clocks that go back (`media/timeline.py`, the only place for such filters;
  `media/packets.py` follows it over the packets: change both together). Time 0 is the moment a player
  shows as 0: `media/start.py` measures how much later the chosen audio starts (`MediaInfo.start`,
  `offset_ms`) and which frame decodes first, and the filter writes the time before as silence. A clip
  is opened at its start only when `media/seek.py` finds its first sound there (ffmpeg goes to a
  keyframe of the picture, which may be later); else the file is read from its beginning. Bound
  a run with its `at_most`, not `-t` (which counts from time 0), and check that nothing was cut
  (`media.convert.check_whole`).
- **Deleting files:** every deletion of a file's content goes through
  `store.repos.deletions.delete_files` (the file and what holds its audio, refused while a
  job reads one, tombstones without name or checksum, a receipt); the caller removes the
  blobs (`TenantBlobs.remove`, best effort; the API through `blob_io`) and completes the
  receipt (`workers.steps.finish_deletion` in the daemons). A receipt counts what its deletion
  removed; content left to the blob sweep is never added to it. An edit's ranges never reach ffmpeg: it decodes to raw
  PCM, `media/edit_audio.py` edits the samples, and the encode reads raw PCM only
  (`formats.PCM_INPUT`); a check of an output decodes it under `formats.output_guard` (its own
  demuxer and decoder only). One time-map format (`core/timemap.py`, schema
  `schemas/speech-time-map-1.json`, `make time-map-schema`; `timemap.composed` for a chain)
  serves conversions and edits. Edit ranges and transcripts share one timeline: the moment a
  player shows as 0. Segment operations are resolved to ranges by the API at submit
  (`api/v1/services/edit_segments.py`); the worker sees only ranges. An edit's
  `retime_transcript_id` makes the output's transcript (`transcript/retime.py`, run by
  `workers/edit_transcript.py`): the document is built field by field from what is safe, so
  what an edit removed is in no field. A field added to `transcript/v1.py` needs a rule there
  (`tests/test_retime.py` fails until it has one); text is cut by the words found in it
  (`transcript/word_cut.py`), never by word segmentation.
- **Retention:** files, transcripts and jobs carry `expires_at`; periods are resolved at
  submit (`core/retention.py`, deployment defaults and caps, tenant values within the cap)
  and stored on the job (`request.expiry`). The housekeeper's retention sweep
  (`housekeeper/retention.py`) finds due rows with `@cross_tenant` queries and deletes per
  tenant through `deletions`, re-checking the expiry under the row lock. Receipts are the
  audit row of every deletion (causes `api`, `delete_source`, `retention`, `job_delete`,
  `expiry`, `purge`). A tenant purge (`tenants purge`, then `housekeeper/purge.py`) deletes
  every row and blob of the tenant except `usage_records`.
  Usage records have no `expires_at`: the sweep deletes those from before the start of the UTC month
  `RETENTION_USAGE_MONTHS` (13) before the current one (`core.retention.usage_kept_from`), of every
  tenant, in pages by id (`usage.expire`: the primary key, no index on `at`), counted from the
  earlier of the database's clock and its own; only the housekeeper's role may. The current month is
  always whole: the quotas sum it, from `ix_usage_records_tenant_id_at_kind_audio_ms` alone. The
  compose examples pass every `RETENTION_*` setting (`tests/test_deploy_examples.py` checks it).
  Rows stored before 0.2.0 get a date only from the operator's `retention backfill`
  (`housekeeper/backfill.py`), by the same rules as new rows (`core.retention.source_expiry`,
  `new_job_expiry`, `job_periods`); never date old rows on their own (that deletes data).
- **Observability:** log lines, metrics and spans carry ids, codes, counts, sizes and
  durations, never transcript text, file names, client references, metadata or audio
  (`tests/test_no_content_in_logs.py` runs a marked file through every process and fails on
  any trace of it). Each command's entry point calls `core.logs.configure` (`LOG_FORMAT`,
  `LOG_LEVEL`; the request id and job id are on every line through context variables), and
  each process calls `core.observability.start` (metrics, tracing, the probe server on
  `METRICS_PORT`). Every metric is declared in `core/metrics.py` with fixed label names;
  label values pass `metrics.label()` and are never ids of a job, file or key; the tenant id
  only through `metrics.tenant()` (`METRICS_TENANT_LABEL`). HTTP routes are counted by
  template. Deployment-wide gauges come from the housekeeper only (`housekeeper/gauges.py`).
  Spans (`core.tracing`, the optional `otel` extra) take only the keys of
  `tracing.ATTRIBUTES` with id-shaped values and record exceptions by type; a job carries
  its creator's `traceparent` (`jobs.trace_parent`, passed to `jobs.create` by the caller) so the
  workers' and the webhook deliveries' spans join that trace. Third parties get no `traceparent`.
  An exception goes into a log line only through `core.error_text.safe_error` (its type and a
  code) or as `exc_info`; `tests/test_log_calls.py` fails on any other way. An error class whose
  every message we write ourselves may derive from `OwnMessage`, and is then logged whole. A
  counter of stored things is incremented after the commit, never inside the transaction.
  uvicorn is started with `core.server_logs.uvicorn_log_config`.

## Build and test

Python 3.13 (`.python-version`; 3.14 is blocked by WhisperX and GigaAM pins), `uv`,
PostgreSQL 19 (`SPECIVO_SPEECH_PG_IMAGE` overrides the image of the test and dev stacks).

```
make install                  # .venv with server, local, s3, daemon-cpu, otel and dev extras
make lint                     # ruff check, ruff format --check, ty check, lint-imports, OpenAPI and transcript schema current, openapi-compat
make openapi-compat           # /v1 only grew since the last release tag (oasdiff; skips without it)
make format                   # ruff --fix and ruff format
make test-db-up               # test PostgreSQL :5455 (TLS on) and S3 server :9455 (tmpfs, project specivo-speech-test)
make test                     # the whole suite (starts the S3 server); ARGS="tests/test_x.py" for a part
make test-db-down
make test-pgbouncer [PGBOUNCER_MODE=session]  # the tests marked pgbouncer through PgBouncer :5456 (starts and stops its stack)
make dev-up / dev-down        # dev stack (project specivo-speech-dev); PROFILES="--profile realtime --profile daemon"
make dev-key [NAME=..]        # a new admin + operator key of tenant "dev" (created when missing); keys only via `specivo-speech keys`
make complexity               # cognitive complexity of the whole package (complexipy)
make complexity-diff          # structure check of this change against the base branch
make supply-chain             # lock hashes, action pins, image digests, uv.lock current (part of lint)
make sandbox-test [SECCOMP=unconfined]  # the media sandbox tests inside the api image (Docker)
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
- **Session state:** nothing may depend on a session surviving a transaction, so every
  process works behind PgBouncer in transaction mode: no session `SET`, `LISTEN` only in the
  queue's listener (off behind a transaction pooler, `DATABASE_POOLER`), no session advisory
  lock (a run that must not overlap takes a lease row, `store/leases.py`), no temporary
  tables, no prepared statements. The test guard refuses such statements
  (`store/guard.py`, `SessionStateError`). Tests that should also pass through PgBouncer are
  marked `pgbouncer` (module `pytestmark`); those that need LISTEN are marked `listen`.
- Tests marked `both_dialects` (module `pytestmark`) also pass on SQLite:
  `SPEECH_TEST_DB=sqlite uv run pytest -m "both_dialects and not s3 and not pg_only"` (a file
  in a temporary directory, no server; CI job `test-sqlite`). Mark the test of a PostgreSQL
  feature in such a module `pg_only`. `tests/databases.py` is what the fixtures do per
  database.
- Tests marked `s3` run against the S3-compatible test server (Versity S3 Gateway in
  `deploy/test/compose.yml`). They fail, not skip, when it is down; deselect them on
  purpose with `-m "not s3"`.
- Docker: one `Dockerfile` with targets `api`, `cpu`, `cuda`; compose examples in
  `deploy/` (`local`, `cpu-server`, `gpu-vm`, `test`; `observability` holds an example
  Prometheus configuration with an overlay per profile in `profiles/` and its target list in
  `targets/`, alert rules and Grafana dashboard). Every service with a probe port gets an
  internal metrics network of its own (`metrics_<service>`) that only Prometheus joins too;
  never one metrics network shared by services (Docker does not filter ports, and the media
  worker must stay isolated). `tests/test_deploy_examples.py` checks it. No weights at
  build time, no tokens as build arguments.

Ports on a development machine: dev API 8037, dev realtime 8038, dev PostgreSQL 5454,
test PostgreSQL 5455, test S3 server 9455, test PgBouncer 5456. Containers listen on 8000.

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

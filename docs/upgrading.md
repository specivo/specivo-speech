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
4. **Migrate** the database: `specivo-speech migrate` with the schema owner's role, or let the API
   do it at start (`MIGRATE_ON_START=true`, the default). Several processes may start at once:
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

## Upgrading to 0.2.0

Languages (added in 0.2.0):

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

Realtime recognition (added in 0.2.0):

- **`POST /v1/recognize` replaces `POST /api/v1/recognize`.** The new route is part of `/v1` and
  its OpenAPI document, with the `/v1` key check and error body (`retryable`, `details`,
  `insufficient_scope` for a missing scope, `internal_error`, `model_unavailable` and
  `unsupported_language` where 0.1.0 answered `invalid_params`, unknown query parameters
  refused). The realtime worker still serves it: route `/v1/recognize` at your reverse proxy to
  the realtime worker, the rest of `/v1` to the API.
- **The 0.1.0 routes are deprecated, not removed.** `POST /api/v1/recognize`,
  `GET /api/v1/recognize/health` and `GET /api/v1/recognize/status` keep their 0.1.0 answers
  (body, codes, ignored unknown query parameters) and add a `Deprecation` header and a `Link` to
  the successor. They will be removed in a later minor release; move clients to `/v1/recognize`
  ([Realtime recognition](integrators/realtime.md#deprecated-routes)).
- **Health check:** point the realtime worker's probe at `GET /readyz` (every pinned model warm
  and the database answering) instead of `GET /api/v1/recognize/health`. The `cpu-server`
  example does. `GET /healthz` answers as soon as the process runs.
- **Several pinned models:** `REALTIME_MODELS` (comma-separated) replaces `REALTIME_MODEL`, which
  still works when `REALTIME_MODELS` is empty. Requests pick a model with `model`, or by
  `language`. `whisper-base` and `whisper-small` may now be pinned (they need the `cpu` image
  built with `CPU_ENGINE_EXTRA=daemon-cpu`, or the `cuda` image). Install every pinned model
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
  [Production](operators/production.md) already has.

Webhooks (added in 0.2.0):

- **A new migration, `0002_webhooks`**, adds the tables `webhook_endpoints` and
  `webhook_deliveries`. It runs with `specivo-speech migrate` (or at the API's start) and changes
  no existing table; `specivo-speech migrate --to 0001_baseline` removes them again.
- **Set `SPEECH_SECRET_KEY`** (32 characters or more, `openssl rand -base64 48`) on the API and on
  the daemons, as a secret. Without it, webhooks are unavailable (`503 webhooks_unavailable`) and
  everything else works as before.
- **Daemons now make outbound HTTPS requests** to the endpoints tenants register. Allow egress to
  the internet on the network of the daemon that delivers them, or set
  `WEBHOOK_DELIVERY_ENABLED=false` on daemons that must not reach out (the media worker of the
  `cpu-server` example sits on an internal network: keep delivery on the inference daemon, or run
  a daemon with `WORKER_POOLS` you choose for it). Receivers on your own network need
  `EGRESS_ALLOW_CIDRS` ([Outbound requests](security/egress.md)).
- **A new scope, `webhooks`**, for keys that manage endpoints; `admin` keys have it already.
  Create keys for it with `specivo-speech keys create --scopes webhooks`.
- **Jobs that ended before the upgrade** have outbox events too (`job.succeeded` and
  `job.failed`, and `job.cancelled`, since 0.1.0). An endpoint receives only events from after
  its registration, so none of them is sent; the daemons mark them dispatched on their first
  passes and delete them after `WEBHOOK_DELIVERIES_KEEP_DAYS`.

Conversions (added in 0.2.0):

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

Edits and deletion (added in 0.2.0):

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

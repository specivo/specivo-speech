# Monitoring

Added in 0.3.0. Every process can export Prometheus metrics and answer liveness and readiness
probes, write its log lines as JSON, and send OpenTelemetry traces. None of these carry
transcript text, file names, client references, metadata or audio. `deploy/observability/` in
the repository holds an example Prometheus configuration, alert rules and a Grafana dashboard.

## The probe port

Set `METRICS_PORT` and every process (API, realtime worker, daemons, housekeeper) serves three
plain-text paths on a small HTTP server of its own, apart from the service port:

| Path | Answers |
|---|---|
| `GET /metrics` | The process's metrics, Prometheus text format 0.0.4 |
| `GET /healthz` | `200 ok` while the process runs |
| `GET /readyz` | `200 ready`, or `503 not ready` |

Any other path is `404`, any other method `405`. There is no key check on this port: keep it on
a private network. It listens on `METRICS_HOST`, the loopback by default; in a container set
`METRICS_HOST=0.0.0.0` and do not publish the port. `METRICS_PORT=0`, the default, starts no
probe server. The compose examples set `METRICS_PORT=9400` on every service, put those services
on internal metrics networks for Prometheus, one per service ([The metrics networks](#the-metrics-networks)), and
use `curl http://127.0.0.1:9400/healthz` as the health check of the daemons, the media worker and
the housekeeper (`local` too since 0.4.0).

What "ready" means per process:

| Process | Ready when |
|---|---|
| API | The same check as its `GET /readyz`: the database and the blob store answer |
| Realtime worker | Every pinned model is loaded and the database answers |
| Daemon | It has registered, and its last heartbeat succeeded within the lease (`JOB_LEASE_SECS`) |
| Housekeeper | It has registered, and its last heartbeat succeeded within 90 s |

`GET /metrics` is also served on the API's port and the realtime worker's port, for a key with
the `operator` scope (`401` without a key, `403` without the scope). It returns the same text for
that one process. Behind a load balancer each scrape reaches one replica, so scrape the probe
ports instead.

```mermaid
flowchart LR
  P["Prometheus"] -->|":9400/metrics"| API["API"]
  P -->|":9400/metrics"| RT["Realtime worker"]
  P -->|":9400/metrics"| D["Inference daemon"]
  P -->|":9400/metrics"| M["Media daemon"]
  P -->|":9400/metrics"| H["Housekeeper"]
  H -->|"queue gauges every 15 s"| DB[("PostgreSQL")]
  G["Grafana"] --> P
```

## Process names

A process names itself the same way in the `process` label of `speech_build_info`, in the `process`
field of a JSON log line and in the default OpenTelemetry service name (`specivo-speech-<process>`):

| Name | Process |
|---|---|
| `api` | The API |
| `realtime` | The realtime worker |
| `daemon` | A worker whose `WORKER_POOLS` are inference pools only |
| `media` | A worker with `WORKER_POOLS=media` |
| `daemon+media` | A worker of both, such as one with the default `WORKER_POOLS`. In a regular expression write `daemon[+]media` |
| `housekeeper` | The housekeeper |
| `local` | The [local profile](local-profile.md), one process |

Logger names (`daemon.worker`, `daemon.media`) name parts of the code, not processes: both workers
write lines of `daemon.worker`.

## Metrics

All are prefixed `speech_`; the client library adds the usual `process_*` metrics. There are no
`_created` series. Label values are bounded: an unexpected value becomes `other`. No label holds a
job, file, key or request id. The tenant label is empty unless `METRICS_TENANT_LABEL=true`; then
it is the tenant's id, never its name.

**HTTP** (API and realtime worker):

| Metric | Type | Labels |
|---|---|---|
| `speech_http_requests_total` | counter | `route` (the template, such as `/v1/jobs/{job_id}`; `unmatched` for an unknown path), `method`, `status` |
| `speech_http_request_seconds` | histogram | `route`, `method`, `status` |
| `speech_http_errors_total` | counter | `status`, `code` (the error code), `quota` (the quota that refused; empty otherwise) |
| `speech_rate_limit_refusals_total` | counter | `limit` (`key`, `tenant`, `failed_keys`, `webhook_sends`) |
| `speech_jobs_submitted_total` | counter | `type`, `pool` |

**Jobs** (daemons; a lease recovery counts where it runs):

| Metric | Type | Labels |
|---|---|---|
| `speech_jobs_finished_total` | counter | `type`, `status` (`succeeded`, `failed`, `cancelled`), `pool` |
| `speech_job_failures_total` | counter | `type`, `pool`, `code`, `outcome` (`retry`, `failed`, `cancelled`) |
| `speech_job_claims_total` | counter | `pool`, `aged` (`true` when ageing raised the priority) |
| `speech_job_queue_wait_seconds` | histogram | `type`, `pool` |
| `speech_job_duration_seconds` | histogram | `type`, `pool` |
| `speech_job_handbacks_total` | counter | `pool` |
| `speech_job_lease_losses_total` | counter | `pool` |
| `speech_job_retries_total` | counter | `pool` |

The queue wait is measured on the database's clock. After a hand-back it includes the time the
job ran before.

**Queue gauges.** Only the housekeeper exports them, refreshed every 15 s, so a dashboard does
not add up copies from several processes. With two housekeepers, aggregate with `max`.

| Metric | Type | Labels |
|---|---|---|
| `speech_jobs_queued` | gauge | `pool` |
| `speech_jobs_running` | gauge | `pool` |
| `speech_queued_audio_seconds` | gauge | `pool` |
| `speech_queue_oldest_wait_seconds` | gauge | `pool` |
| `speech_job_expired_leases` | gauge | `pool` |
| `speech_workers_alive` | gauge | `pool`, `kind` (heard from within 5 minutes) |
| `speech_webhook_pending` | gauge | none (since 0.4.0 without the deliveries of suspended tenants) |
| `speech_webhook_suspended` | gauge | `kind`: `deliveries` and `events` (not yet turned into deliveries) that wait until their suspended tenant is activated. Added in 0.4.0 |

The webhook gauges count up to 100,000 of each. What waits for a suspended tenant is kept for the
whole suspension, without an age limit, and the activation sends all of it
([Webhooks of a suspended tenant](../architecture/queue.md#webhooks-of-a-suspended-tenant)): look at
`speech_webhook_suspended` first, since a large backlog can then raise `SpeechWebhooksBacklog`
until it is sent.

**Stages and models:**

| Metric | Type | Labels |
|---|---|---|
| `speech_stage_duration_seconds` | histogram | `stage`, `model`, `device` |
| `speech_stage_rtf` | histogram | `stage`, `model`, `device` (stage seconds per audio second; lower is faster) |
| `speech_stage_failures_total` | counter | `stage`, `model`, `code` |
| `speech_model_loaded` | gauge | `model`, `device` |
| `speech_model_load_seconds` | histogram | `model`, `device` |
| `speech_model_evictions_total` | counter | `model`, `device`, `reason` (`room`, `idle`) |
| `speech_worker_memory_bytes` | gauge | `pool` (the daemon's pools joined with `,`) |

**Audio and media:**

| Metric | Type | Labels |
|---|---|---|
| `speech_audio_seconds_processed_total` | counter | `kind` (`transcription`, `conversion`, `edit`, `recognize`), `model`, `location` (always `local`), `tenant` |
| `speech_media_seconds_total` | counter | `type` (`prepare`, `conversion`, `edit`), `tenant` |
| `speech_media_tool_runs_total` | counter | `operation` (`ffmpeg`, `ffprobe`), `result` |
| `speech_media_tool_seconds` | histogram | `operation`, `result` |

`result` is `ok`, `exit`, `crash`, `memory`, `cpu`, `timeout`, `output`, `signal`, `stopped`,
`sandbox` or `error`.

**Realtime worker:**

| Metric | Type | Labels |
|---|---|---|
| `speech_recognize_requests_total` | counter | `model` (`none` before routing), `code` (`ok` or the error code) |
| `speech_recognize_seconds` | histogram | `model`, `code` |
| `speech_recognize_wait_seconds` | histogram | `model` (the wait for the model's gate) |

**Housekeeper and build:**

| Metric | Type | Labels |
|---|---|---|
| `speech_webhook_deliveries_total` | counter | `result` (`delivered`, `retry`, `failed`) |
| `speech_url_fetches_total` | counter | `result` of each attempt of a [fetch by URL](fetch-by-url.md) (`fetched`, `retry`, `failed`). Added in 0.4.0 |
| `speech_retention_deleted_total` | counter | `kind` (`files`, `transcripts`, `jobs`, `tombstones`, `receipts`, `idempotency_keys`, `webhook_deliveries`, `usage_records`, `tenants_purged`, `blobs_removed`) |
| `speech_build_info` | gauge | `version`, `process` ([process names](#process-names)) |

Jobs and processed audio are counted once their transaction is committed: a create or a finish
that is rolled back counts nothing. When the connection breaks during the commit itself, nobody
knows its outcome and nothing is counted, so after such a failure a counter can be one short of
the database.

### Series that exist from the start

A labelled series appears when its labels are first used. Created by its first event, a counter
or histogram would start at 1, and `rate()`, `increase()` and `histogram_quantile(rate(...))`
would never see that event: on a quiet deployment most calls, and the first error of each kind,
would not show. So each process creates at its start, at 0, the series whose label values it
knows in advance, and `rate()` works from the first call:

| Process | Series at 0 from the start |
|---|---|
| API | `speech_http_requests_total` for every route, method and status the API documents (the statuses of each operation in `/v1/openapi.json`, plus the probes); `speech_http_request_seconds` for each route's success statuses; `speech_rate_limit_refusals_total` for `failed_keys`, `key`, `tenant` and `webhook_sends`; `speech_jobs_submitted_total` for each job type and the pools it starts in |
| Realtime worker | the same HTTP series for its routes; `speech_rate_limit_refusals_total` (without `webhook_sends`); `speech_recognize_requests_total` for each pinned model with `ok`, `error` and every error code `POST /v1/recognize` documents except `rate_limited` (answered by the key check, before the call is counted), and for `none` with the same error codes; `speech_recognize_seconds` of each model's `ok` answers; `speech_recognize_wait_seconds` and `speech_model_load_seconds` of each model; `speech_audio_seconds_processed_total` with `kind="recognize"` per model; `speech_media_tool_runs_total` for `ffmpeg` and `ffprobe` with every `result`, `speech_media_tool_seconds` with `result="ok"` |
| Daemon (every pool) | for each job type and pool it claims from: `speech_job_queue_wait_seconds`, `speech_job_duration_seconds`, `speech_jobs_finished_total` with each final status (`succeeded` only in the job type's last pool: a transcription leaves `media` by a hand-over), and `speech_job_failures_total` with every code a failed job of that pool can carry and the outcomes it can have (the pool's generic code `transcription_failed` or `media_failed`, and errors that are retried such as `model_not_installed`: `retry` and `failed`; permanent ones: `failed`); per pool: `speech_job_claims_total` (`aged` both ways), `speech_job_handbacks_total`, `speech_job_retries_total`. Lease recovery runs in every daemon and takes back jobs of every pool, so `speech_job_lease_losses_total`, and `speech_jobs_finished_total` (`failed`, `cancelled`) and `speech_job_failures_total` (`worker_crashed`) of every job type and pool, are primed in every daemon |
| Daemon with `inference` | for every model it can load: `speech_model_load_seconds`, `speech_stage_duration_seconds` and `speech_stage_rtf` of each stage the model runs (a recogniser that detects the language also for `language_id`), `speech_audio_seconds_processed_total` with `kind="transcription"` per recogniser |
| Daemon with `media` | the media tool series as on the realtime worker; `speech_media_seconds_total` for `prepare`, `conversion` and `edit`; `speech_audio_seconds_processed_total` for `conversion` and `edit` |
| Housekeeper | `speech_retention_deleted_total` for every kind; `speech_webhook_suspended` for both kinds; `speech_webhook_deliveries_total` for every result while webhook delivery is on; `speech_url_fetches_total` for every result while fetching by URL is on |

A few primed pairs never occur in practice (an audio error with `model="none"`, a routing error
with a model) and stay at 0. Models in `WARM_MODELS` load before the series are primed, so their
first load shows only in the raw histogram.

Not primed, because their label values are not known in advance or would multiply the series:
`speech_http_errors_total` (status, code and quota), `unmatched` routes and statuses a route does
not document, the latency of error answers, `speech_job_failures_total` with outcome
`cancelled`, `speech_stage_failures_total`, `speech_model_evictions_total`, and every series with
a tenant id (`speech_audio_seconds_processed_total` and `speech_media_seconds_total` with
`METRICS_TENANT_LABEL=true`). For these the first event of each label set is visible only in the
raw counter, not in `rate()`.

The primed series add to every scrape: the API exports about a thousand `speech_http_*` lines
at 0 (each histogram series is 16 lines).

## Status routes

The metrics show trends; two routes with the operator's key show the moment:

- `GET /v1/admin/status` on the API: open jobs per pool, and since 0.3.0 per pool
  `queued_audio_secs` (seconds of audio queued: the probed duration, or before the probe the
  length in a WAV, AIFF or FLAC header, or the input's size at `ADMISSION_AUDIO_KBPS`; jobs queued before 0.3.0 count 0) and
  `oldest_wait_secs` (how long the oldest claimable job has waited, on the database's clock).
  Each worker shows its `encoders` (the encoders of the conversion presets its ffmpeg has:
  `libopus`, `aac`, `flac`, and since 0.4.0 `libmp3lame` and `pcm_s16le` of the custom formats; `null`
  when not checked). When ffmpeg lacks an encoder or a container format of a preset or a format, or could not be
  asked, the worker's log says so at its start, with the reason. Realtime workers are not listed.
- `GET /v1/recognize/status` on each realtime worker: per pinned model `ready`, `waiting`,
  `busy`, `idle_secs` and `load_error`, and the decode and body slots in use
  ([Realtime recognition](../integrators/realtime.md)).

A job's own history (`GET /v1/jobs/{job_id}/events`) shows how long it waited: the `claimed`
event's `data.wait_ms` is the time from becoming claimable to the claim.

## The example stack

`deploy/observability/` holds:

- `prometheus.yml`: a scrape job `specivo-speech` that reads its targets from `targets/*.yml`
  (file-based discovery);
- `compose.yml`: Prometheus and Grafana, listening on `127.0.0.1:9090` and `127.0.0.1:3000`
  (`PROMETHEUS_PORT`, `GRAFANA_PORT`). `GRAFANA_ADMIN_PASSWORD` is required. It joins no speech
  network and mounts no target list by itself;
- `profiles/`: one compose overlay per deployment (`cpu-server.yml`, `gpu-vm.yml`, `local.yml`,
  and `local-realtime.yml` and `local-daemon.yml` for the local profiles), which attaches
  Prometheus to the metrics networks of those services and mounts the matching list;
- `targets/`: the target lists, with the same names, of each deployment's service names on port
  9400. Each target carries a `service` label (the compose service name);
- `alerts.yml`: seven alert rules;
- `grafana-dashboard.json`: a dashboard (uid `specivo-speech`) with rows for the queue, stage
  speed, outcomes, the API, realtime recognition, and models, workers and the housekeeper;
- `grafana/`: Grafana's provisioning of the data source and the dashboard.

### The metrics networks

Since 0.4.0 every compose example gives each service that has a probe port (the API, the
realtime worker, the daemons, the media worker and the housekeeper) one more network of its own,
`metrics_<service>`: internal (no way out), and joined by that service and Prometheus only.
Prometheus reaches every probe port that way, never joins a database network, and no two
services share a network for metrics.

**Never put two services on one metrics network.** A Docker network does not filter ports: on a
shared network every service could reach every other one's ports (the API, the realtime worker,
every probe port) and Prometheus's unauthenticated query API. The media worker decodes untrusted
files; it must keep reaching only its database network and, on its own metrics network,
Prometheus. Prometheus, in turn, can reach every port of each service it scrapes. A service can
still read Prometheus's query API (the scraped metrics); keep its admin and lifecycle APIs off
(no `--web.enable-admin-api`, no `--web.enable-lifecycle`), as the example does.

```mermaid
flowchart LR
  P["Prometheus"] --- NA["metrics_api"] --- A["API :9400"]
  P --- NR["metrics_realtime"] --- R["Realtime :9400"]
  P --- ND["metrics_daemon"] --- D["Daemon :9400"]
  P --- NM["metrics_media"] --- M["Media :9400"]
  P --- NH["metrics_housekeeper"] --- H["Housekeeper :9400"]
  G["Grafana"] --> P
```

In `cpu-server` and `gpu-vm` the networks are named `speech_metrics_<service>`
(`speech_metrics_api`, ..., `speech_metrics_housekeeper`); `SPEECH_METRICS_NETWORKS` sets
another prefix, the same value in the deployment's `.env` and for the observability stack.
`local` names them after the compose project, so several local stacks can run side by side:
`specivo-speech-dev_metrics_<service>` for `make dev-up` (set `SPEECH_METRICS_NETWORKS` to
`<project>_metrics` for the observability stack of another project). Every deployment creates
its networks itself. Two `cpu-server` or `gpu-vm` deployments on one host need a prefix each:
with the same names, the second would join the first one's networks.

Start the deployment, then the observability stack with the overlay of your deployment:

```sh
GRAFANA_ADMIN_PASSWORD=... docker compose -f deploy/observability/compose.yml \
  -f deploy/observability/profiles/cpu-server.yml -p speech-observability up -d
```

For `local`, add `-f deploy/observability/profiles/local-realtime.yml` and
`-f deploy/observability/profiles/local-daemon.yml` for the profiles you started. Open
Prometheus's targets page (`http://127.0.0.1:9090/targets`) and check that every target is `up`.

To scrape another worker (a second media worker), give it a `metrics_<name>` network of its own in
the deployment, and add that network and a target line to the overlay and its list; restart
Prometheus after editing a list (an edit that replaces the file is not seen by the running
container). In `gpu-vm`, a daemon with `IDLE_EXIT_AFTER_SECS` is down while it is stopped, so
`SpeechProcessDown` fires for it: silence it there or drop the target. A GPU daemon from
`compose.pool.yml` runs on another host, outside these networks: scrape its probe port over the
private link (the comment on `METRICS_PORT` in that file) with a target of its private address.

Take the observability stack down (`docker compose -f ... -p speech-observability down`) before
`docker compose down` of the deployment, and bring it up again after the deployment's `up`:
Docker does not remove a network that Prometheus is still attached to, and a Prometheus that was
only stopped refers to the old networks once the deployment recreates them. A plain `up -d` of
the deployment leaves the networks alone.

Pin the image versions you run; the tags in the file are examples.

| Alert | Fires when |
|---|---|
| `SpeechQueueWaitHigh` | A pool's oldest claimable job has waited more than 15 minutes, for 10 minutes |
| `SpeechNoLiveWorker` | A pool has queued jobs and no live worker, for 5 minutes. For a pool started on demand ([`INFERENCE_POOLS`](gpu-machine.md#a-pool-of-its-own)) it also fires while the machine takes longer than that to start: exclude the pool or raise `for` |
| `SpeechExpiredLeases` | A pool has expired leases for 10 minutes: no daemon runs the lease sweep |
| `SpeechJobFailuresHigh` | More than 3 jobs of a pool failed in the last hour, for 15 minutes |
| `SpeechServerErrors` | More than 5 % of the requests answer `5xx`, for 10 minutes |
| `SpeechWebhooksBacklog` | More than 1000 webhook deliveries are pending, for 15 minutes. Also after the activation of a tenant with a large backlog |
| `SpeechProcessDown` | A scrape target does not answer, for 5 minutes |

## Logs

The processes log to standard error. With `LOG_FORMAT=text` the HTTP server's access log goes to
standard output. `docker compose logs` shows both.

- `LOG_FORMAT=text` (the default): `<time> [<LEVEL>] <logger>: <message>`, then
  ` request_id=… job_id=…` when they are set.
- `LOG_FORMAT=json`: one object per line on standard error with `time`, `level`, `logger`, `process`, `message`,
  `request_id`, `job_id`, `exc_type` and `exc`.

Every line of a request carries its `X-Request-Id`, which the client also sees in the answer and
in an error body's `request_id`; every line of a job carries the job's id. When a job fails, the
daemon logs the stack and the type of each exception in the chain, never their messages, since
an engine's message can quote the transcript. An exception that nothing catches, in the main
thread or another one, is a log line of the logger `process`, and the process ends with the
exit code it would have had.

`LOG_LEVEL=DEBUG` does not reach the storage libraries (`botocore`, `boto3`, `urllib3`,
`s3transfer`): at that level they log object URLs, headers and signatures.

Two things are not log lines. An invalid setting stops the start with plain text,
`specivo-speech: <what is wrong>`, and exit code 2, whatever `LOG_FORMAT` says. The commands of
the operator, `specivo-speech migrate` among them, print their errors in full.

The lines of the HTTP server (uvicorn: start and stop, unexpected errors, the access log of
`--access-log`) have the same fields with `LOG_FORMAT=json`, the access log's `request_id`
included, under the loggers `uvicorn.error` and `uvicorn.access`. With `LOG_FORMAT=text` they
keep uvicorn's own format. Neither holds a query string. `LOG_LEVEL` does not apply to them, and
`api --reload` (development) always logs them as text.

### Errors in log lines

A line about a failure names the exception's type and a code, never its message: the message can
quote a row, an object's key or a file's tags.

| What failed | What the line says |
|---|---|
| A database statement | `IntegrityError (UniqueViolation, SQLSTATE 23505)`; on SQLite the error's name, such as `SQLITE_FULL` |
| A database connection | `OperationalError (OperationalError, connection_refused)`, or `auth_failed`, `refused_by_pg_hba`, `timeout`, `name_resolution`, `too_many_connections`, `starting_up`, `shutting_down`, `network_unreachable`, `connection_lost`, `no_such_database_or_role`, `no_connect_right`, `no_password`, `no_such_socket`, `tls` |
| S3 storage | `ClientError (SlowDown, HTTP 503)` |
| A file or the network | `OSError (ENOSPC)`, the operating system's error name |
| A media tool | `ToolFailed: exit (exit 1)`: the reason and the exit code |
| Memory of a device | `RuntimeError (out_of_memory)` |
| The service's own checks (settings, models, sandbox, scratch space, refused media) | The whole message |

An error raised from another one names both: `BlobError from ClientError (AccessDenied, HTTP 403)`.
The words for a database connection come from the English message of the server or of libpq: one in
another language (`lc_messages`) gives the types alone. For a database error's details, such as the constraint, look in the database's own log at the
line's time. What ffmpeg printed is in no log: run it on the file by hand.

### Shipping the logs

The compose examples keep Docker's `json-file` driver. A log shipper that reads containers' logs
through the Docker socket gets full control of the host's containers. With the `journald` logging
driver instead, the lines go to the host's journal and a shipper (such as Promtail or Grafana
Alloy) reads them from there, without the socket. In a `compose.override.yml`, per service:

```yaml
services:
  speech-api:
    logging:
      driver: journald
      options:
        tag: "specivo-speech/{{.Name}}"
```

The tag becomes the journal's `SYSLOG_IDENTIFIER`, so the shipper can select the speech services
by its prefix and label each line with the container's name. The journal's own size limits then
apply instead of `max-size` and `max-file`; `docker compose logs` keeps working.

## Tracing

Off by default; `OTEL_ENABLED=true` turns it on. The images have what it needs. An installation
from the package needs the `otel` extra (`pip install 'specivo-speech[otel]'`): without it the
process stops at start with a message.

Spans go out over OTLP/HTTP; the exporter reads the standard `OTEL_EXPORTER_OTLP_ENDPOINT`,
`OTEL_EXPORTER_OTLP_HEADERS` and the other `OTEL_EXPORTER_OTLP_*` variables.
`OTEL_SERVICE_NAME` defaults to `specivo-speech-<process>` ([process names](#process-names)); one value for a whole deployment
names every process the same.

In the compose examples, set them in `.env`: every service reads the whole file (`env_file`),
the `OTEL_*` variables included. A variable set to nothing is removed before the exporter starts,
so an empty `OTEL_EXPORTER_OTLP_ENDPOINT=` means "not set".

### A collector in the compose examples

In all three profiles the daemon and the media worker are on internal networks only: they cannot
reach a collector on another host or on the host itself. Run the collector as a container that
joins the metrics network of each service, as Prometheus does, and leave the services' own
networks as they are. For `cpu-server`, in a compose file of the collector's own:

```yaml
services:
  otel-collector:
    image: otel/opentelemetry-collector   # pin a version; its configuration is yours
    networks: [out, speech_api, speech_realtime, speech_daemon, speech_media, speech_housekeeper]
networks:
  out:   # to where the collector sends the traces
  speech_api: {external: true, name: speech_metrics_api}
  speech_realtime: {external: true, name: speech_metrics_realtime}
  speech_daemon: {external: true, name: speech_metrics_daemon}
  speech_media: {external: true, name: speech_metrics_media}
  speech_housekeeper: {external: true, name: speech_metrics_housekeeper}
```

and `OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318` for the deployment. `gpu-vm` has no
realtime worker; `local` names its networks `<project>_metrics_<service>`. The collector then
reaches every service: make it listen for OTLP only and never forward requests. Do not give the
services one shared network instead; the media worker, which decodes untrusted files, must reach
no other service. The daemon of `compose.pool.yml` is on an ordinary network and reaches a
collector by its address.

| Span | Where |
|---|---|
| `HTTP <method>` | The API and the realtime worker; continues the client's `traceparent` |
| `job` | One per claim, a child of the request that created the job, even hours later |
| `stage`, `model.load`, `media.tool` | Inside a job |
| `webhook.delivery` | The housekeeper; one per attempt, a child of the request that created the job, next to its `job` spans. The test delivery of an endpoint has a trace of its own |

A request that creates a job (`POST /v1/transcriptions`, `/v1/conversions`, `/v1/edits`) may send
a W3C `traceparent` (version `00`, non-zero ids; an invalid one is ignored). The job keeps the
trace context, so the workers' spans join the request's trace. The column also keeps a client's
valid `traceparent` when tracing is off on the API. Span attributes are ids, codes, numbers and
durations only; an error is recorded as `error.type` and an ERROR status whose description is the
exception's type, never its message.

A client's valid `traceparent` chooses the trace id and the sampling flag: with the default
sampler (`parentbased_always_on`), a client that sends the flag `00` leaves its requests and their
jobs untraced, and one that sends `01` has them traced. To decide it yourself, remove the header
at the reverse proxy.

A `webhook.delivery` span has `webhook.delivery.id`, `webhook.endpoint.id`, `webhook.event.type`,
`webhook.attempt` (from 1), `tenant.id`, `http.response.status_code` (when the receiver answered),
`outcome` (`delivered`, `retry` or `failed`) and, after a failure, `error.code`, the delivery's
`last_error`. It holds nothing of the receiver's URL, the headers, the payload or the answer. The
receiver gets no `traceparent`: it belongs to someone else.

## What's next

- [Settings](settings.md#logs-metrics-and-tracing)
- [Production checklist](production.md)
- [Hardening checklist](hardening.md)

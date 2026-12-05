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
probe server. The compose examples set `METRICS_PORT=9400` on every service; `cpu-server` and
`gpu-vm` use `curl http://127.0.0.1:9400/healthz` as the health check of the daemons, the media
worker and the housekeeper.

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
| `speech_webhook_pending` | gauge | none |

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
| `speech_retention_deleted_total` | counter | `kind` (`files`, `transcripts`, `jobs`, `tombstones`, `receipts`, `idempotency_keys`, `webhook_deliveries`, `tenants_purged`, `blobs_removed`) |
| `speech_build_info` | gauge | `version`, `process` |

`speech_jobs_submitted_total` is counted inside the create transaction, so a create that is
rolled back is still counted.

## Status routes

The metrics show trends; two routes with the operator's key show the moment:

- `GET /v1/admin/status` on the API: open jobs per pool, and since 0.3.0 per pool
  `queued_audio_secs` (seconds of audio queued: the probed duration, or before the probe the
  input's size at `ADMISSION_AUDIO_KBPS`; jobs queued before 0.3.0 count 0) and
  `oldest_wait_secs` (how long the oldest claimable job has waited, on the database's clock).
  Each worker shows its `encoders` (the encoders of the conversion presets its ffmpeg has:
  `libopus`, `aac`, `flac`; `null` when
  not checked). Realtime workers are not listed.
- `GET /v1/recognize/status` on each realtime worker: per pinned model `ready`, `waiting`,
  `busy`, `idle_secs` and `load_error`, and the decode and body slots in use
  ([Realtime recognition](../integrators/realtime.md)).

A job's own history (`GET /v1/jobs/{job_id}/events`) shows how long it waited: the `claimed`
event's `data.wait_ms` is the time from becoming claimable to the claim.

## The example stack

`deploy/observability/` holds:

- `prometheus.yml`: a scrape job `specivo-speech` with the `cpu-server` service names on port
  9400;
- `alerts.yml`: seven alert rules;
- `grafana-dashboard.json`: a dashboard (uid `specivo-speech`) with rows for the queue, stage
  speed, outcomes, the API, realtime recognition, and models, workers and the housekeeper;
- `grafana/`: Grafana's provisioning of the data source and the dashboard;
- `compose.yml`: Prometheus and Grafana on the external network `speech_net`, listening on
  `127.0.0.1:9090` and `127.0.0.1:3000` (`PROMETHEUS_PORT`, `GRAFANA_PORT`).
  `GRAFANA_ADMIN_PASSWORD` is required.

```sh
GRAFANA_ADMIN_PASSWORD=... docker compose -f deploy/observability/compose.yml -p speech-observability up -d
```

**Prometheus must reach every service's network.** The example attaches Prometheus to
`speech_net` only. In `cpu-server` that network holds only the API and the realtime worker: the
daemon and the media worker sit on the media database network (`MEDIA_DB_NETWORK`, default
`speech_media_db`) and the housekeeper on `db_net`. As shipped, three of the five targets do
not resolve, `SpeechProcessDown` fires for them, and the queue gauges (from the housekeeper)
never arrive. Add those networks to the `prometheus` service in a `compose.override.yml`, or
give the services a network of their own for metrics, and check that every target is `up` in
Prometheus. `prometheus.yml` names the `cpu-server` services; the `local` and `gpu-vm` examples
use other service names and networks, so adapt its targets there.

Pin the image versions you run; the tags in the file are examples.

| Alert | Fires when |
|---|---|
| `SpeechQueueWaitHigh` | A pool's oldest claimable job has waited more than 15 minutes, for 10 minutes |
| `SpeechNoLiveWorker` | A pool has queued jobs and no live worker, for 5 minutes |
| `SpeechExpiredLeases` | A pool has expired leases for 10 minutes: no daemon runs the lease sweep |
| `SpeechJobFailuresHigh` | More than 3 jobs of a pool failed in the last hour, for 15 minutes |
| `SpeechServerErrors` | More than 5 % of the requests answer `5xx`, for 10 minutes |
| `SpeechWebhooksBacklog` | More than 1000 webhook deliveries are pending, for 15 minutes |
| `SpeechProcessDown` | A scrape target does not answer, for 5 minutes |

## Logs

The processes log to standard output.

- `LOG_FORMAT=text` (the default): `<time> [<LEVEL>] <logger>: <message>`, then
  ` request_id=… job_id=…` when they are set.
- `LOG_FORMAT=json`: one object per line with `time`, `level`, `logger`, `process`, `message`,
  `request_id`, `job_id`, `exc_type` and `exc`.

Every line of a request carries its `X-Request-Id`, which the client also sees in the answer and
in an error body's `request_id`; every line of a job carries the job's id. When a job fails, the
daemon logs the stack and the type of each exception in the chain, never their messages, since
an engine's message can quote the transcript. uvicorn's own loggers keep uvicorn's format.

## Tracing

Off by default. It needs the `otel` extra (`pip install 'specivo-speech[otel]'`, or an image
built with it; the shipped images do not include it yet) and `OTEL_ENABLED=true`. With
`OTEL_ENABLED=true` and no extra, the process stops at start with a message.

Spans go out over OTLP/HTTP; the exporter reads the standard `OTEL_EXPORTER_OTLP_ENDPOINT`,
`OTEL_EXPORTER_OTLP_HEADERS` and the other `OTEL_EXPORTER_OTLP_*` variables.
`OTEL_SERVICE_NAME` defaults to `specivo-speech-<process>`.

| Span | Where |
|---|---|
| `HTTP <method>` | The API and the realtime worker; continues the client's `traceparent` |
| `job` | One per claim, a child of the request that created the job, even hours later |
| `stage`, `model.load`, `media.tool` | Inside a job |

A request that creates a job (`POST /v1/transcriptions`, `/v1/conversions`, `/v1/edits`) may send
a W3C `traceparent` (version `00`, non-zero ids; an invalid one is ignored). The job keeps the
trace context, so the workers' spans join the request's trace. The column also keeps a client's
valid `traceparent` when tracing is off on the API. Span attributes are ids, codes, numbers and
durations only; an error is recorded as `error.type` and an ERROR status whose description is the
exception's type, never its message. Webhook deliveries have no spans.

## What's next

- [Settings](settings.md#logs-metrics-and-tracing)
- [Production checklist](production.md)
- [Hardening checklist](hardening.md)

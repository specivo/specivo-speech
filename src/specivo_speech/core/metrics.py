"""The metrics of every process, in one registry, in the Prometheus text format.

Every metric of the service is defined here, so the list below is the whole contract (the
example dashboard in ``deploy/observability/`` reads it). A process exports the metrics it
touches; the rest stay without series.

Labels are bounded: route templates (never a path with ids), methods, statuses, error
codes, pool, stage, model and device names, job types. Never a job, file, key or request
id, a file name, a URL or any content. A value outside its kind's shape becomes
``other`` (``label``). The tenant label exists only on the per-tenant metrics and only
with ``METRICS_TENANT_LABEL=true`` (``configure``); it is the tenant's id, never its name.
Without it the label is empty, which Prometheus treats as absent.

Which process exports what:

- API: ``speech_http_*``, ``speech_rate_limit_refusals_total``, ``speech_jobs_submitted_total``.
- Realtime: ``speech_http_*``, ``speech_recognize_*``, ``speech_model_*``,
  ``speech_audio_seconds_processed_total``.
- Daemon: ``speech_job_*`` (claims, waits, durations, failures, hand-backs, lease losses,
  retries), ``speech_jobs_finished_total``, ``speech_stage_*``, ``speech_model_*``,
  ``speech_media_*``, ``speech_audio_seconds_processed_total``, ``speech_worker_memory_bytes``.
- Housekeeper: the deployment-wide gauges read from the database every 15 seconds
  (``speech_jobs_queued``, ``speech_jobs_running``, ``speech_queued_audio_seconds``,
  ``speech_queue_oldest_wait_seconds``, ``speech_job_expired_leases``,
  ``speech_workers_alive``, ``speech_webhook_pending``, ``speech_webhook_suspended``),
  ``speech_webhook_deliveries_total``, ``speech_retention_deleted_total``.
- Every process: ``speech_build_info`` and the ``process_*`` metrics of the Prometheus
  client (memory, CPU, open files; on Linux).

Primed series: a labelled series exists only once its labels are used, and a counter or
histogram made by its first event starts at 1, so ``rate()`` and ``increase()`` never see
that event. Each process therefore creates at its start, at 0 (``prime``), the series whose
label values it knows in advance: its routes, models, pools, stages and outcome codes. The
label values come from the constants the emitting code uses, next to that code.
"""

from __future__ import annotations

import os
import re
import resource
import sys
import uuid
from collections.abc import Iterable

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    ProcessCollector,
    disable_created_metrics,
    generate_latest,
)
from prometheus_client.exposition import CONTENT_TYPE_LATEST

# No `_created` series beside every counter and histogram: twice the series for nothing.
disable_created_metrics()

REGISTRY = CollectorRegistry(auto_describe=True)
ProcessCollector(registry=REGISTRY)

CONTENT_TYPE = CONTENT_TYPE_LATEST

# Seconds: a request (5 ms to 1 min), a queue wait or a job (1 s to 6 h), a stage.
_REQUEST_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)
_WAIT_BUCKETS = (0.5, 1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0, 3600.0, 3 * 3600.0, 6 * 3600.0)
_STAGE_BUCKETS = (0.1, 0.5, 1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0, 3600.0)
_RTF_BUCKETS = (0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 2.0, 5.0)
_LOAD_BUCKETS = (0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 40.0, 60.0, 120.0, 300.0)

# -- HTTP (API and realtime) ---------------------------------------------------------

HTTP_REQUESTS = Counter(
    "speech_http_requests_total", "Answered HTTP requests.", ("route", "method", "status"), registry=REGISTRY
)
HTTP_SECONDS = Histogram(
    "speech_http_request_seconds",
    "Time from the request to the end of its answer.",
    ("route", "method", "status"),
    buckets=_REQUEST_BUCKETS,
    registry=REGISTRY,
)
HTTP_ERRORS = Counter(
    "speech_http_errors_total",
    "Error answers by error code; quota: the quota that refused it (429 queue_full, quota_exceeded, 413 too_large).",
    ("status", "code", "quota"),
    registry=REGISTRY,
)
RATE_LIMIT_REFUSALS = Counter(
    "speech_rate_limit_refusals_total",
    "429 rate_limited answers by the limit that refused: key, tenant, failed_keys (the throttle of failed "
    "lookups) or webhook_sends (test and redeliver).",
    ("limit",),
    registry=REGISTRY,
)

# -- jobs ----------------------------------------------------------------------------

JOBS_SUBMITTED = Counter("speech_jobs_submitted_total", "Jobs created (API).", ("type", "pool"), registry=REGISTRY)
JOBS_FINISHED = Counter(
    "speech_jobs_finished_total",
    "Jobs that ended: succeeded, failed or cancelled (counted where it ended: a worker, or the lease sweep).",
    ("type", "status", "pool"),
    registry=REGISTRY,
)
JOB_FAILURES = Counter(
    "speech_job_failures_total",
    "Failed attempts by error code; outcome: retry (queued again), failed (the job ended) or cancelled.",
    ("type", "pool", "code", "outcome"),
    registry=REGISTRY,
)
JOB_CLAIMS = Counter(
    "speech_job_claims_total",
    "Claims; aged=true when ageing raised the job's priority (PRIORITY_AGING_MINUTES).",
    ("pool", "aged"),
    registry=REGISTRY,
)
QUEUE_WAIT = Histogram(
    "speech_job_queue_wait_seconds",
    "From the moment a job became claimable in its pool (run_after) to its claim, by the database clock; "
    "after a hand-back it includes the time the job ran before (run_after is kept, as for ageing).",
    ("type", "pool"),
    buckets=_WAIT_BUCKETS,
    registry=REGISTRY,
)
JOB_SECONDS = Histogram(
    "speech_job_duration_seconds",
    "Time a worker spent on one claim of a job (one pool's part of it).",
    ("type", "pool"),
    buckets=_WAIT_BUCKETS,
    registry=REGISTRY,
)
HANDBACKS = Counter("speech_job_handbacks_total", "Jobs handed back at shutdown.", ("pool",), registry=REGISTRY)
LEASE_LOSSES = Counter(
    "speech_job_lease_losses_total",
    "Jobs whose lease ran out and that the sweep took back.",
    ("pool",),
    registry=REGISTRY,
)
RETRIES = Counter("speech_job_retries_total", "Failed attempts queued again.", ("pool",), registry=REGISTRY)

# The deployment's queue, read from the database by the housekeeper.
JOBS_QUEUED = Gauge("speech_jobs_queued", "Queued jobs of every tenant.", ("pool",), registry=REGISTRY)
JOBS_RUNNING = Gauge("speech_jobs_running", "Running jobs of every tenant.", ("pool",), registry=REGISTRY)
QUEUED_AUDIO = Gauge(
    "speech_queued_audio_seconds",
    "Audio of the queued jobs (probed, or estimated before the probe).",
    ("pool",),
    registry=REGISTRY,
)
OLDEST_WAIT = Gauge(
    "speech_queue_oldest_wait_seconds",
    "How long the longest-waiting claimable job has been claimable (0: none waits).",
    ("pool",),
    registry=REGISTRY,
)
EXPIRED_LEASES = Gauge(
    "speech_job_expired_leases", "Running jobs whose lease ran out, not yet swept.", ("pool",), registry=REGISTRY
)
WORKERS_ALIVE = Gauge(
    "speech_workers_alive", "Workers heard from within 5 minutes.", ("pool", "kind"), registry=REGISTRY
)
WEBHOOK_PENDING = Gauge(
    "speech_webhook_pending", "Webhook deliveries of active tenants not yet sent.", registry=REGISTRY
)
WEBHOOK_SUSPENDED = Gauge(
    "speech_webhook_suspended",
    "Webhook deliveries and events that wait for their suspended tenant.",
    ("kind",),
    registry=REGISTRY,
)

# -- stages and models ---------------------------------------------------------------

STAGE_SECONDS = Histogram(
    "speech_stage_duration_seconds",
    "Time a stage ran (its tries, without waits and model loads).",
    ("stage", "model", "device"),
    buckets=_STAGE_BUCKETS,
    registry=REGISTRY,
)
STAGE_RTF = Histogram(
    "speech_stage_rtf",
    "A stage's time divided by the audio's duration (lower is faster; 0.1: an hour in six minutes).",
    ("stage", "model", "device"),
    buckets=_RTF_BUCKETS,
    registry=REGISTRY,
)
STAGE_FAILURES = Counter(
    "speech_stage_failures_total", "Stages that failed, by error code.", ("stage", "model", "code"), registry=REGISTRY
)
MODEL_LOADED = Gauge(
    "speech_model_loaded", "1 while the model is loaded in this process.", ("model", "device"), registry=REGISTRY
)
MODEL_LOAD_SECONDS = Histogram(
    "speech_model_load_seconds",
    "Time to load a model.",
    ("model", "device"),
    buckets=_LOAD_BUCKETS,
    registry=REGISTRY,
)
MODEL_EVICTIONS = Counter(
    "speech_model_evictions_total",
    "Models unloaded to make room for another, or after MODEL_IDLE_UNLOAD_SECS (reason: room, idle).",
    ("model", "device", "reason"),
    registry=REGISTRY,
)
WORKER_MEMORY = Gauge(
    "speech_worker_memory_bytes", "Resident memory of this worker process.", ("pool",), registry=REGISTRY
)

# -- audio, media, recognize ---------------------------------------------------------

AUDIO_PROCESSED = Counter(
    "speech_audio_seconds_processed_total",
    "Audio seconds of finished work (kind: transcription, conversion, edit, recognize; location: local).",
    ("kind", "model", "location", "tenant"),
    registry=REGISTRY,
)
MEDIA_SECONDS = Counter(
    "speech_media_seconds_total",
    "Seconds of media the media pool prepared, converted or edited (probed duration).",
    ("type", "tenant"),
    registry=REGISTRY,
)
MEDIA_TOOL_RUNS = Counter(
    "speech_media_tool_runs_total",
    "ffmpeg and ffprobe runs; result: ok, or why it failed (exit, crash, memory, cpu, timeout, output, signal, "
    "stopped, sandbox).",
    ("operation", "result"),
    registry=REGISTRY,
)
MEDIA_TOOL_SECONDS = Histogram(
    "speech_media_tool_seconds",
    "Time of one tool run.",
    ("operation", "result"),
    buckets=_STAGE_BUCKETS,
    registry=REGISTRY,
)
RECOGNIZE_REQUESTS = Counter(
    "speech_recognize_requests_total",
    "POST /v1/recognize calls by model and outcome (ok or the error code).",
    ("model", "code"),
    registry=REGISTRY,
)
RECOGNIZE_SECONDS = Histogram(
    "speech_recognize_seconds",
    "Whole recognize calls.",
    ("model", "code"),
    buckets=_REQUEST_BUCKETS,
    registry=REGISTRY,
)
RECOGNIZE_WAIT = Histogram(
    "speech_recognize_wait_seconds",
    "Wait for the model's gate.",
    ("model",),
    buckets=_REQUEST_BUCKETS,
    registry=REGISTRY,
)

# -- housekeeper ---------------------------------------------------------------------

WEBHOOK_DELIVERIES = Counter(
    "speech_webhook_deliveries_total",
    "Webhook attempts; result: delivered, retry (failed, tried again later), failed (out of attempts).",
    ("result",),
    registry=REGISTRY,
)
URL_FETCHES = Counter(
    "speech_url_fetches_total",
    "Fetch-by-URL attempts; result: fetched, retry (failed, tried again later), failed (for good).",
    ("result",),
    registry=REGISTRY,
)
RETENTION_DELETED = Counter(
    "speech_retention_deleted_total", "Rows the retention sweep deleted, by kind.", ("kind",), registry=REGISTRY
)

BUILD_INFO = Gauge(
    "speech_build_info", "1, with the release and the process.", ("version", "process"), registry=REGISTRY
)

# -- labels --------------------------------------------------------------------------

OTHER = "other"
# ``speech_audio_seconds_processed_total{location}``: processed by this deployment.
LOCAL = "local"
_LABEL = re.compile(r"^[A-Za-z0-9_.:@/{}+-]{1,100}$")
_tenant_label = False


def configure(*, tenant_label: bool) -> None:
    """``METRICS_TENANT_LABEL``."""
    global _tenant_label
    _tenant_label = tenant_label


def label(value: object) -> str:
    """A label value: ids of a bounded set (models, codes, pools) as they are; anything
    else (spaces, quotes, very long values) is ``other``. Empty stays empty."""
    if value is None or value == "":
        return ""
    text = str(value)
    return text if _LABEL.match(text) else OTHER


def prime(metric: Counter | Gauge | Histogram, label_sets: Iterable[Iterable[str]]) -> None:
    """Create each series of ``metric`` at 0 without counting anything (a histogram's
    ``_bucket``, ``_count`` and ``_sum`` alike), so the first event moves it from 0 to 1."""
    for values in label_sets:
        metric.labels(*(label(v) for v in values))


def prime_audio(kind: str, model_ids: Iterable[str | None], location: str = LOCAL) -> None:
    """``speech_audio_seconds_processed_total`` of ``kind`` and each model at 0 (``None``:
    work without a model), at ``location`` (``local``, or ``remote`` for the calls to remote
    engines). Not with ``METRICS_TENANT_LABEL``: the tenants are not known in advance."""
    if not _tenant_label:
        prime(AUDIO_PROCESSED, [(kind, model or "", location, "") for model in model_ids])


def prime_media_seconds(types: Iterable[str]) -> None:
    """``speech_media_seconds_total`` of each type at 0 (not with ``METRICS_TENANT_LABEL``)."""
    if not _tenant_label:
        prime(MEDIA_SECONDS, [(kind, "") for kind in types])


def tenant(tenant_id: uuid.UUID | str | None) -> str:
    """The ``tenant`` label: the tenant's id with ``METRICS_TENANT_LABEL``, else empty."""
    return str(tenant_id) if _tenant_label and tenant_id is not None else ""


def resident_bytes() -> float:
    """This process's resident memory: ``/proc/self/statm`` on Linux, else the peak
    (``getrusage``, the only portable figure)."""
    try:
        with open("/proc/self/statm", encoding="ascii") as statm:
            return float(int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError, IndexError):
        pass
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return float(peak if sys.platform == "darwin" else peak * 1024)


def track_memory(pool: str) -> None:
    """``speech_worker_memory_bytes`` of this worker, read at each scrape."""
    WORKER_MEMORY.labels(label(pool)).set_function(resident_bytes)


def render() -> bytes:
    """Every metric of this process in the Prometheus text format."""
    return generate_latest(REGISTRY)


def started(process: str, version: str) -> None:
    BUILD_INFO.labels(label(version), process).set(1)

"""Metrics, probes, log lines and tracing of every process (``core.metrics``, ``core.probe_server``,
``core.logs``, ``core.tracing``), and what the API, the workers and the housekeeper export."""

from __future__ import annotations

import builtins
import json
import logging
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client.parser import text_string_to_metric_families

from specivo_speech.api import rate_limit
from specivo_speech.api.v1.http import SpeechAPI
from specivo_speech.blob.base import BlobStore
from specivo_speech.blob.local import LocalBlobStore
from specivo_speech.core import keys, logs, metrics, observability, probe_server, tracing
from specivo_speech.core.settings import ConfigurationError, DaemonSettings
from specivo_speech.housekeeper.gauges import QueueGauges
from specivo_speech.queue.config import QueueConfig
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import job_events, jobs
from specivo_speech.store.repos import keys as key_repo
from tests import helpers, v1
from tests.conftest import Tenant, auth_headers, operator_headers
from tests.test_realtime import _client, _h, _make, _wav, create_key
from tests.test_worker import _submit, _worker

TRACEPARENT = f"00-{'a1' * 16}-{'b2' * 8}-01"


def _value(name: str, **labels: str) -> float:
    """A sample's value in this process's registry (0 when it has none)."""
    found = metrics.REGISTRY.get_sample_value(name, labels)
    return found or 0.0


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing.use_provider(provider)
    try:
        yield exporter
    finally:
        tracing.shutdown()


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return LocalBlobStore(tmp_path / "blobs")


# -- labels and the text format --------------------------------------------------------


def test_label_values_are_bounded() -> None:
    assert metrics.label("whisper-small") == "whisper-small"
    assert metrics.label("/v1/jobs/{job_id}") == "/v1/jobs/{job_id}"
    assert metrics.label(None) == "" and metrics.label("") == ""
    assert metrics.label("a file name.wav") == metrics.OTHER  # a space: never an id
    assert metrics.label("x" * 101) == metrics.OTHER


def test_the_tenant_label_is_empty_unless_turned_on() -> None:
    tenant_id = uuid.UUID(int=5)
    assert metrics.tenant(tenant_id) == ""
    metrics.configure(tenant_label=True)
    try:
        assert metrics.tenant(tenant_id) == str(tenant_id)
    finally:
        metrics.configure(tenant_label=False)


def test_every_metric_parses_and_is_named_speech_or_process() -> None:
    families = list(text_string_to_metric_families(metrics.render().decode()))
    names = {f.name for f in families}
    assert {"speech_job_queue_wait_seconds", "speech_stage_rtf", "speech_http_requests"} <= names
    assert all(n.startswith(("speech_", "process_")) for n in names)
    assert not any(n.endswith("_created") for n in names)


# -- the probe server ------------------------------------------------------------------


def _get(url: str, method: str = "GET") -> tuple[int, str, str]:
    request = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as answer:
            return answer.status, answer.headers["Content-Type"], answer.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers["Content-Type"], exc.read().decode()


def test_the_probe_server_serves_metrics_health_and_readiness() -> None:
    ready = threading.Event()
    server = probe_server.ProbeServer("127.0.0.1", 0, ready.is_set).start()
    base = f"http://127.0.0.1:{server.port}"
    try:
        status, ctype, body = _get(f"{base}/metrics")
        assert status == 200 and ctype.startswith("text/plain") and "speech_build_info" in body
        assert _get(f"{base}/healthz")[:1] == (200,)
        assert _get(f"{base}/readyz")[0] == 503
        ready.set()
        assert _get(f"{base}/readyz")[0] == 200
        assert _get(f"{base}/nothing")[0] == 404
        assert _get(f"{base}/metrics", "POST")[0] == 405
    finally:
        server.stop()


def test_a_readiness_check_that_raises_is_not_ready() -> None:
    def broken() -> bool:
        raise RuntimeError("down")

    server = probe_server.ProbeServer("127.0.0.1", 0, broken).start()
    try:
        assert _get(f"http://127.0.0.1:{server.port}/readyz")[0] == 503
    finally:
        server.stop()


def test_port_zero_starts_no_server() -> None:
    assert probe_server.start("127.0.0.1", 0, lambda: True) is None


def test_liveness_needs_a_recent_heartbeat() -> None:
    now = [100.0]
    live = observability.Liveness(30, clock=lambda: now[0])
    assert not live.ready()
    live.beat()
    assert live.ready()
    now[0] += 31
    assert not live.ready()
    live.beat()
    live.stopped()
    assert not live.ready()


# -- log lines -------------------------------------------------------------------------


def _record(message: str = "hello", **extra: Any) -> logging.LogRecord:
    record = logging.LogRecord("daemon.job", logging.INFO, __file__, 1, message, (), None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_text_lines_end_with_the_request_and_job() -> None:
    line = logs.TextFormatter().format(_record(request_id="r-1", job_id="j-1"))
    assert line.endswith("daemon.job: hello request_id=r-1 job_id=j-1")
    assert logs.TextFormatter().format(_record()).endswith("daemon.job: hello")


def test_json_lines_are_one_object_each() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = _record(request_id=None, job_id="j-2")
        record.exc_info = sys.exc_info()
    event = json.loads(logs.JsonFormatter("daemon").format(record))
    assert event["level"] == "INFO" and event["process"] == "daemon" and event["job_id"] == "j-2"
    assert "request_id" not in event and event["exc_type"] == "ValueError"


def test_configure_replaces_its_own_handler_and_keeps_others() -> None:
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    settings = DaemonSettings(LOG_FORMAT="json", LOG_LEVEL="warning")
    try:
        logs.configure("daemon", settings)
        logs.configure("daemon", settings)
        ours = [h for h in root.handlers if h not in before]
        assert len(ours) == 1 and isinstance(ours[0].formatter, logs.JsonFormatter)
        assert root.level == logging.WARNING
    finally:
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
        root.setLevel(level)


def test_a_failure_is_logged_with_its_stack_and_types_but_no_message() -> None:
    spoken = "".join(["zeb", "ra4410"])  # not in any source line the stack quotes
    try:
        try:
            raise RuntimeError(spoken)
        except RuntimeError as inner:
            raise ValueError(f"after {spoken}") from inner
    except ValueError as exc:
        stack = logs.stack_without_messages(exc)
    assert "zebra4410" not in stack
    assert "builtins.RuntimeError" in stack and "builtins.ValueError" in stack
    assert stack.index("RuntimeError") < stack.index("which led to") < stack.index("ValueError")
    assert "test_a_failure_is_logged_with_its_stack" in stack  # the frames stay


def test_a_bad_log_setting_stops_the_start() -> None:
    with pytest.raises(ConfigurationError, match="LOG_FORMAT"):
        DaemonSettings(LOG_FORMAT="xml")  # ty: ignore[invalid-argument-type]


# -- the process name ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("worker_pools", "name"),
    [
        ("media", "media"),
        ("inference", "daemon"),
        ("gpu", "daemon"),
        ("gpu,cpu", "daemon"),
        ("inference,media", "daemon+media"),
        ("media,gpu", "daemon+media"),
    ],
)
def test_a_worker_is_named_after_its_pools(monkeypatch: pytest.MonkeyPatch, worker_pools: str, name: str) -> None:
    """The same name in the log lines, ``speech_build_info`` and the spans' service name."""
    from specivo_speech.workers import daemon_main

    monkeypatch.setenv("WORKER_POOLS", worker_pools)
    monkeypatch.setenv("LOG_FORMAT", "json")
    services: list[str] = []
    logged: list[str] = []

    def run() -> None:
        handler = next(h for h in root.handlers if h not in before)
        logged.append(json.loads(handler.format(_record()))["process"])

    monkeypatch.setattr(daemon_main, "_run", run)
    monkeypatch.setattr(tracing, "setup", lambda process, settings: services.append(process))
    monkeypatch.setattr(daemon_main, "serve", lambda *args: (False, 0))
    monkeypatch.setattr(daemon_main, "mark_stopped", lambda worker_id: None)
    monkeypatch.setattr(daemon_main, "prime_metrics", lambda pools, manager: None)
    monkeypatch.setattr("specivo_speech.store.engine.dispose_sync", lambda: None)
    root = logging.getLogger()
    before, level = list(root.handlers), root.level
    metrics.BUILD_INFO.clear()
    try:
        daemon_main.main()
        settings = DaemonSettings()
        config = QueueConfig.from_settings(settings)
        daemon_main._serve(settings, daemon_main.Registered(uuid.uuid4(), config, None, None))
        ((sample,),) = [family.samples for family in metrics.BUILD_INFO.collect()]
    finally:
        metrics.BUILD_INFO.clear()
        for handler in [h for h in root.handlers if h not in before]:
            root.removeHandler(handler)
        root.setLevel(level)
    assert (logged, services, sample.labels["process"]) == ([name], [name], name)
    assert metrics.label(name) == name


# -- tracing ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        (TRACEPARENT, True),
        (f"00-{'0' * 32}-{'b2' * 8}-01", False),  # zero trace id
        (f"00-{'a1' * 16}-{'0' * 16}-01", False),  # zero span id
        (f"01-{'a1' * 16}-{'b2' * 8}-01", False),  # unknown version
        (TRACEPARENT.upper(), False),
        ("garbage", False),
        (None, False),
    ],
)
def test_traceparent_validation(value: str | None, valid: bool) -> None:
    assert (tracing.valid_traceparent(value) is not None) is valid


def test_without_tracing_spans_are_no_ops_and_the_incoming_traceparent_is_kept() -> None:
    assert not tracing.enabled()
    with tracing.span("job", job_id="x") as span:
        span.set("job.id", "x")
    token = tracing.with_incoming(TRACEPARENT)
    try:
        assert tracing.current_traceparent() == TRACEPARENT
    finally:
        tracing.reset_incoming(token)
    assert tracing.current_traceparent() is None


def test_span_attributes_are_only_allowed_ids(spans: InMemorySpanExporter) -> None:
    with tracing.span("stage", stage="recognition", model_id="whisper-small") as span:
        span.set("file.name", "notes.wav")  # not an allowed key
        span.set("error.code", "words with spaces")  # not id-shaped
        span.set("audio.ms", 1500)
    (finished,) = spans.get_finished_spans()
    assert dict(finished.attributes or {}) == {"stage": "recognition", "model.id": "whisper-small", "audio.ms": 1500}


def test_a_span_continues_a_traceparent_and_records_errors_by_type(spans: InMemorySpanExporter) -> None:
    with pytest.raises(KeyError), tracing.span("job", parent=TRACEPARENT):
        raise KeyError("secret words")
    (finished,) = spans.get_finished_spans()
    assert format(finished.context.trace_id, "032x") == "a1" * 16
    assert finished.parent is not None and format(finished.parent.span_id, "016x") == "b2" * 8
    assert finished.attributes is not None and finished.attributes["error.type"] == "KeyError"
    assert finished.events == ()  # no exception event: its message could carry content
    assert finished.status.description == "KeyError"  # the type, never the message


def test_tracing_on_without_the_extra_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def no_otel(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("opentelemetry"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_otel)
    with pytest.raises(ConfigurationError, match="otel"):
        tracing.setup("daemon", DaemonSettings(OTEL_ENABLED=True))
    assert not tracing.enabled()
    assert tracing.setup("daemon", DaemonSettings()) is False


# -- the API ---------------------------------------------------------------------------


async def test_metrics_need_the_operator_scope(client: AsyncClient) -> None:
    assert (await client.get("/metrics")).status_code == 401
    assert (await client.get("/metrics", headers=auth_headers())).status_code == 403
    resp = await client.get("/metrics", headers=operator_headers())
    assert resp.status_code == 200 and resp.headers["Content-Type"].startswith("text/plain")
    assert "speech_http_requests_total" in resp.text


async def test_requests_count_by_route_template_never_by_path(client: AsyncClient) -> None:
    job = await v1.create_job(client)
    before = _value("speech_http_requests_total", route="/v1/jobs/{job_id}", method="GET", status="200")
    assert (await client.get(f"/v1/jobs/{job['id']}", headers=auth_headers())).status_code == 200
    after = _value("speech_http_requests_total", route="/v1/jobs/{job_id}", method="GET", status="200")
    assert after == before + 1
    assert (await client.get("/v1/no-such-thing", headers=auth_headers())).status_code == 404
    text = metrics.render().decode()
    assert job["id"] not in text and 'route="unmatched"' in text


async def test_error_answers_count_by_code_and_quota(client: AsyncClient) -> None:
    before = _value("speech_http_errors_total", status="404", code="not_found", quota="")
    await client.get(f"/v1/jobs/{uuid.UUID(int=9)}", headers=auth_headers())
    assert _value("speech_http_errors_total", status="404", code="not_found", quota="") == before + 1


async def test_rate_limit_refusals_count_by_limit(client: AsyncClient, north: Tenant) -> None:
    limited = create_key(north, "limited", ["read"])
    with begin() as conn:
        key_repo.set_rate_limits(conn, keys.key_prefix(limited), {rate_limit.KEY_REQUESTS_PER_MINUTE: 1})
    before = _value("speech_rate_limit_refusals_total", limit="key")
    headers = {"Authorization": f"Bearer {limited}"}
    statuses = [(await client.get("/v1/jobs", headers=headers)).status_code for _ in range(3)]
    assert statuses == [200, 429, 429]  # the second refusal comes without a key lookup
    assert _value("speech_rate_limit_refusals_total", limit="key") == before + 2
    rate_limit.clear()


async def test_a_job_keeps_the_clients_traceparent(client: AsyncClient, north: Tenant) -> None:
    file = await v1.upload(client)
    resp = await client.post(
        "/v1/transcriptions", json={"file_id": file["id"]}, headers={**auth_headers(), "traceparent": TRACEPARENT}
    )
    assert resp.status_code == 202, resp.text
    with begin() as conn:
        job = jobs.get(conn, north.context, uuid.UUID(resp.json()["id"]))
    assert job is not None and job.trace_parent == TRACEPARENT
    # an invalid header is ignored
    resp = await client.post(
        "/v1/transcriptions", json={"file_id": file["id"]}, headers={**auth_headers(), "traceparent": "00-zz"}
    )
    with begin() as conn:
        job = jobs.get(conn, north.context, uuid.UUID(resp.json()["id"]))
    assert job is not None and job.trace_parent is None


def test_with_tracing_the_jobs_spans_continue_its_stored_traceparent(
    north: Tenant, blobs: BlobStore, spans: InMemorySpanExporter
) -> None:
    job_id = _submit(north, blobs, trace_parent=TRACEPARENT)
    with begin() as conn:
        job = jobs.get(conn, north.context, job_id)
    assert job is not None and job.trace_parent == TRACEPARENT
    assert _worker(blobs).round(threading.Event())
    finished = spans.get_finished_spans()
    (job_span,) = [s for s in finished if s.name == "job"]
    assert format(job_span.context.trace_id, "032x") == "a1" * 16
    assert job_span.parent is not None and format(job_span.parent.span_id, "016x") == "b2" * 8
    assert job_span.attributes is not None and job_span.attributes["outcome"] == "succeeded"
    stages = [s for s in finished if s.name == "stage"]
    assert stages and all(s.parent is not None and s.parent.span_id == job_span.context.span_id for s in stages)


_CREATES: dict[str, dict[str, Any]] = {
    "transcription": {"url": "/v1/transcriptions"},
    "multipart": {"url": "/v1/transcriptions"},
    "conversion": {"url": "/v1/conversions", "json": {"preset": "archive"}},
    "edit": {"url": "/v1/edits", "json": {"operations": [{"start_ms": 0, "end_ms": 10}]}},
}


@pytest.mark.parametrize("create", sorted(_CREATES))
async def test_submitted_jobs_count_once_committed_and_never_for_a_replay(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, create: str
) -> None:
    kind = "transcription" if create == "multipart" else create

    def submitted() -> float:
        return _value("speech_jobs_submitted_total", type=kind, pool="media")

    spec = _CREATES[create]
    files = {"file": ("a.wav", v1.CONTENT, "audio/wav")} if create == "multipart" else None
    body = None if files else {"file_id": (await v1.upload(client))["id"], **spec.get("json", {})}
    headers = {**auth_headers(), "Idempotency-Key": "count-once"}
    before = submitted()
    for _ in range(2):  # the second is the first one's answer again
        resp = await client.post(spec["url"], json=body, files=files, headers=headers)
        assert resp.status_code == 202, resp.text
    assert submitted() == before + 1

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("after the job's row, before the commit")

    monkeypatch.setattr(job_events, "add", broken)
    with pytest.raises(RuntimeError):
        await client.post(spec["url"], json=body, files=files, headers=auth_headers())
    assert submitted() == before + 1


async def test_fastapis_own_telemetry_stays_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its spans would carry the path and the query string (``client_ref``): with an SDK
    provider set for the whole process, a request gives a span on a plain app and none on ours."""
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider)
    monkeypatch.setenv("FASTAPI_OTEL_AUTO_CONFIGURE", "true")

    async def spans_of(app: FastAPI) -> int:
        exporter.clear()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            await c.get("/nothing?client_ref=x")
        return len(exporter.get_finished_spans())

    assert await spans_of(FastAPI()) > 0
    assert await spans_of(SpeechAPI()) == 0


def test_every_image_is_built_with_the_otel_extra() -> None:
    dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text(encoding="utf-8")
    installs = [c for c in dockerfile.replace("\\\n", " ").splitlines() if "uv sync" in c and "--extra" in c]
    assert len(installs) == 6 and all("--extra otel" in c for c in installs)


def test_with_tracing_off_no_sdk_or_exporter_is_imported() -> None:
    """Every image has the ``otel`` extra: off, it costs no import."""
    code = (
        "import sys; from specivo_speech.core import tracing; "
        "from specivo_speech.core.settings_observability import ObservabilitySettings as S; "
        "assert tracing.setup('api', S(OTEL_ENABLED=False)) is False\n"
        "with tracing.span('job'): pass\n"
        "print([m for m in sys.modules if m.startswith('opentelemetry')])"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60)
    assert done.stdout.strip() == "[]"


# -- the workers -----------------------------------------------------------------------


def test_a_finishing_transaction_rolled_back_counts_no_audio(
    north: Tenant, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def seconds() -> float:
        name = "speech_audio_seconds_processed_total"
        return sum(s.value for m in metrics.REGISTRY.collect() for s in m.samples if s.name == name)

    _submit(north, blobs, max_attempts=1)
    before, add = seconds(), job_events.add

    def broken(conn: Any, tenant: Any, job_id: Any, kind: str, *args: Any, **kwargs: Any) -> Any:
        if kind == "succeeded":  # written after the usage record
            raise RuntimeError("before the commit")
        return add(conn, tenant, job_id, kind, *args, **kwargs)

    monkeypatch.setattr(job_events, "add", broken)
    _worker(blobs).round(threading.Event())
    assert seconds() == before
    monkeypatch.setattr(job_events, "add", add)
    _submit(north, blobs)
    _worker(blobs).round(threading.Event())
    assert seconds() > before


def test_a_job_leaves_its_wait_stage_speed_and_end_in_the_metrics(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    helpers.set_run_after(job_id, 12)
    labels = {"type": "transcription", "pool": "inference"}
    waits = _value("speech_job_queue_wait_seconds_count", **labels)
    wait_sum = _value("speech_job_queue_wait_seconds_sum", **labels)
    done = _value("speech_jobs_finished_total", status="succeeded", **labels)
    rtf = _value("speech_stage_rtf_count", stage="recognition", model="whisper-small", device="cpu")
    assert _worker(blobs).round(threading.Event())
    assert _value("speech_job_queue_wait_seconds_count", **labels) == waits + 1
    assert 11 <= _value("speech_job_queue_wait_seconds_sum", **labels) - wait_sum < 60
    assert _value("speech_jobs_finished_total", status="succeeded", **labels) == done + 1
    assert _value("speech_stage_rtf_count", stage="recognition", model="whisper-small", device="cpu") == rtf + 1
    with begin() as conn:
        (claimed,) = [e for e in job_events.list_for_job(conn, north.context, job_id) if e.kind == "claimed"]
    assert claimed.data is not None and claimed.data["wait_ms"] >= 11_000


def test_an_aged_claim_is_counted(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    helpers.set_run_after(job_id, 7200)
    before = _value("speech_job_claims_total", pool="inference", aged="true")
    worker = _worker(blobs, config=QueueConfig(pools=("inference",), aging_secs=1800, poll_secs=0.01))
    assert worker.round(threading.Event())
    assert _value("speech_job_claims_total", pool="inference", aged="true") == before + 1


def test_a_failed_attempt_counts_by_code(north: Tenant, blobs: BlobStore) -> None:
    from tests.fake_host import FakeHost

    job_id = _submit(north, blobs)
    before = _value("speech_job_retries_total", pool="inference")
    assert _worker(blobs, FakeHost(fail=RuntimeError("engine broke"))).round(threading.Event())
    with begin() as conn:
        job = jobs.get(conn, north.context, job_id)
    assert job is not None and job.status == "queued"
    assert _value("speech_job_retries_total", pool="inference") == before + 1


def test_a_job_ended_by_the_lease_sweep_is_counted(north: Tenant, blobs: BlobStore) -> None:
    from specivo_speech.queue import recovery
    from tests.test_worker import _expire_all_leases

    _submit(north, blobs)
    helpers.claim(pools=("inference",))
    labels = {"type": "transcription", "pool": "inference"}
    before = _value("speech_jobs_finished_total", status="failed", **labels)
    crashed = _value("speech_job_failures_total", code="worker_crashed", outcome="failed", **labels)
    _expire_all_leases()
    assert recovery.recover_expired_leases(max_lease_losses=1)
    assert _value("speech_jobs_finished_total", status="failed", **labels) == before + 1
    assert _value("speech_job_failures_total", code="worker_crashed", outcome="failed", **labels) == crashed + 1


# -- the housekeeper and the operator's status ----------------------------------------


def test_the_queue_gauges_read_the_deployment(north: Tenant, blobs: BlobStore) -> None:
    job_id = _submit(north, blobs)
    helpers.set_run_after(job_id, 30)
    helpers.register_inference_worker()
    assert QueueGauges().refresh()
    assert _value("speech_jobs_queued", pool="inference") == 1
    assert _value("speech_jobs_running", pool="media") == 0
    assert 29 <= _value("speech_queue_oldest_wait_seconds", pool="inference") < 120
    assert _value("speech_workers_alive", pool="inference", kind="inference") >= 1
    assert _value("speech_webhook_pending") == 0


async def test_admin_status_shows_each_pools_wait_and_audio(client: AsyncClient, north: Tenant) -> None:
    job = await v1.create_job(client)
    helpers.set_run_after(uuid.UUID(job["id"]), 45)
    status = (await client.get("/v1/admin/status", headers=operator_headers())).json()
    pools = {p["name"]: p for p in status["pools"]}
    media = pools["media"]
    assert media["queued"] == 1 and 44 <= media["oldest_wait_secs"] < 120
    assert media["queued_audio_secs"] == 0  # not probed yet
    assert pools["inference"]["oldest_wait_secs"] == 0


# -- realtime --------------------------------------------------------------------------


async def test_recognize_calls_count_by_model_and_outcome(db, north: Tenant) -> None:
    key = create_key(north, "phone", ["recognize"])
    operator = create_key(north, "ops", ["recognize"])
    app, _ = _make(db)
    before = _value("speech_recognize_requests_total", model="gigaam-v4-ctc", code="ok")
    async with _client(app) as c:
        assert (await c.post("/v1/recognize", content=_wav(), headers=_h(key))).status_code == 200
        assert (await c.post("/v1/recognize", content=b"not audio", headers=_h(key))).status_code == 400
        assert (await c.get("/metrics", headers=_h(operator))).status_code == 403
    assert _value("speech_recognize_requests_total", model="gigaam-v4-ctc", code="ok") == before + 1
    assert _value("speech_recognize_wait_seconds_count", model="gigaam-v4-ctc") >= 1


def test_an_empty_otel_variable_is_removed_so_the_sdk_sees_it_unset() -> None:
    from specivo_speech.core import observability

    environ = {"OTEL_EXPORTER_OTLP_ENDPOINT": "", "OTEL_SERVICE_NAME": "speech", "LOG_LEVEL": ""}
    observability.drop_empty_otel_variables(environ)
    assert environ == {"OTEL_SERVICE_NAME": "speech", "LOG_LEVEL": ""}


def test_start_removes_an_empty_otel_variable_before_the_sdk_is_set_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """``observability.start`` scrubs the empty OTEL_* variables before anything reads them."""
    import os
    from types import SimpleNamespace

    from specivo_speech.core import observability as observability_module

    seen: dict[str, bool] = {}
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    monkeypatch.setattr(observability_module.metrics, "configure", lambda **kwargs: None)
    monkeypatch.setattr(observability_module.metrics, "started", lambda process, version: None)

    def tracing_setup(process: str, settings: object) -> None:
        seen["endpoint_present"] = "OTEL_EXPORTER_OTLP_ENDPOINT" in os.environ

    monkeypatch.setattr(observability_module.tracing, "setup", tracing_setup)
    monkeypatch.setattr(
        observability_module.probe_server, "start", lambda host, port, ready: SimpleNamespace(stop=lambda: None)
    )
    # Only the three attributes start() reads: a stand-in for the settings object.
    settings = SimpleNamespace(metrics_tenant_label=False, metrics_host="127.0.0.1", metrics_port=0)
    observability_module.start("test", settings)  # ty: ignore[invalid-argument-type]
    assert seen == {"endpoint_present": False}

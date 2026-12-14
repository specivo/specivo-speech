"""Series created at 0 when a process starts (``core.metrics.prime``), so ``rate()`` and
``increase()`` see the first event of each label set: the API's and the realtime worker's
routes, the realtime worker's models, the daemon's pools, models and stages, the media
tools, and the housekeeper's webhook attempts and retention deletions."""

from __future__ import annotations

import json
import typing
from collections.abc import Iterable
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from prometheus_client.metrics import MetricWrapperBase

from specivo_speech.api.v1 import http, observe
from specivo_speech.api.v1.schemas.jobs import JobType
from specivo_speech.core import metrics, pools
from specivo_speech.core.settings import RealtimeSettings
from specivo_speech.engines.pool import Budget, ModelPool
from specivo_speech.pipeline import runner as stage_runner
from specivo_speech.realtime.service import RecognizeService
from specivo_speech.registry import catalogue
from specivo_speech.registry.catalogue import Catalogue, Kind, ModelEntry
from tests.test_realtime import FakeRecognizer

Series = tuple[str, tuple[tuple[str, str], ...]]


@pytest.fixture(autouse=True)
def _as_at_process_start() -> None:
    """No labelled series yet: the registry is the process's, so the tests that ran before have
    created (and counted in) some of the series these tests expect priming to create."""
    for collector in set(metrics.REGISTRY._names_to_collectors.values()):
        if isinstance(collector, MetricWrapperBase):
            collector.clear()


def _samples() -> dict[Series, float]:
    return {
        (s.name, tuple(sorted(s.labels.items()))): s.value
        for family in metrics.REGISTRY.collect()
        for s in family.samples
    }


def _key(name: str, **labels: str) -> Series:
    return name, tuple(sorted(labels.items()))


def _assert_primed(before: dict[Series, float], expected: Iterable[Series]) -> None:
    """Every expected series exists now; those that did not exist before are at 0."""
    after = _samples()
    missing = [s for s in expected if s not in after]
    assert not missing, missing[:5]
    new = {s: v for s, v in after.items() if s not in before and s[0].startswith("speech_")}
    assert new, "priming created no series"
    assert not [s for s, v in new.items() if v != 0][:5]


# -- the API -------------------------------------------------------------------------


def _documented() -> list[tuple[str, str, str]]:
    doc = json.loads(Path("schemas/openapi-v1.json").read_text())
    return [
        (path, method.upper(), status)
        for path, operations in doc["paths"].items()
        for method, operation in operations.items()
        for status in operation["responses"]
        if status.isdigit()
    ]


def test_the_api_primes_its_routes_rate_limits_and_submissions() -> None:
    from specivo_speech.api.main import app, prime_metrics

    before = _samples()
    prime_metrics(app)
    expected = [
        _key("speech_http_requests_total", route="/v1/jobs/{job_id}", method="GET", status="200"),
        _key("speech_http_requests_total", route="/v1/jobs/{job_id}", method="GET", status="404"),
        _key("speech_http_request_seconds_bucket", route="/v1/files", method="POST", status="201", le="0.1"),
        _key("speech_http_request_seconds_count", route="/v1/transcriptions", method="POST", status="202"),
        _key("speech_rate_limit_refusals_total", limit="webhook_sends"),
        _key("speech_rate_limit_refusals_total", limit="failed_keys"),
        _key("speech_jobs_submitted_total", type="transcription", pool="media"),
        _key("speech_jobs_submitted_total", type="edit", pool="media"),
    ]
    _assert_primed(before, expected)


async def _realtime_started() -> FastAPI:
    """The realtime app through its lifespan, with a fake model (no database: tests pass
    their models, so the start skips the schema and the engine)."""
    from specivo_speech.realtime.main import create_app

    settings = RealtimeSettings().model_copy(update={"keepwarm_secs": 0})
    service = RecognizeService(FakeRecognizer(), settings.max_waiting, settings.wait_secs)
    service.mark_ready()
    app = create_app(service=service, settings=settings)
    async with app.router.lifespan_context(app):
        pass
    return app


async def test_the_realtime_worker_primes_its_routes_models_and_tools() -> None:
    before = _samples()
    await _realtime_started()
    model = FakeRecognizer.model_id
    expected = [
        _key("speech_http_requests_total", route="/v1/recognize", method="POST", status="200"),
        _key("speech_http_requests_total", route="/v1/recognize", method="POST", status="503"),
        _key("speech_http_request_seconds_count", route="/v1/recognize", method="POST", status="200"),
        _key("speech_recognize_requests_total", model=model, code="ok"),
        _key("speech_recognize_requests_total", model=model, code="busy"),
        _key("speech_recognize_requests_total", model=model, code="deadline_exceeded"),
        _key("speech_recognize_requests_total", model=model, code="error"),
        _key("speech_recognize_requests_total", model="none", code="model_unavailable"),
        _key("speech_recognize_seconds_count", model=model, code="ok"),
        _key("speech_recognize_wait_seconds_count", model=model),
        _key("speech_model_load_seconds_count", model=model, device="cpu"),
        _key("speech_audio_seconds_processed_total", kind="recognize", model=model, location="local", tenant=""),
        _key("speech_media_tool_runs_total", operation="ffmpeg", result="ok"),
        _key("speech_media_tool_runs_total", operation="ffprobe", result="timeout"),
        _key("speech_rate_limit_refusals_total", limit="tenant"),
    ]
    _assert_primed(before, expected)
    after = _samples()
    assert _key("speech_recognize_requests_total", model="none", code="ok") not in after
    # answered by the key check, before the call is counted
    assert _key("speech_recognize_requests_total", model=model, code="rate_limited") not in after


async def test_every_documented_route_and_status_is_primed() -> None:
    """The checked-in ``/v1`` document is the contract: each operation's documented
    statuses have their series in the process that serves it (the API or the realtime worker)."""
    from specivo_speech.api.main import app, prime_metrics

    prime_metrics(app)
    await _realtime_started()
    after = _samples()
    missing = [
        row
        for row in _documented()
        if _key("speech_http_requests_total", route=row[0], method=row[1], status=row[2]) not in after
    ]
    assert not missing, missing[:5]


# -- the daemon ----------------------------------------------------------------------


def _entry(base: str, new_id: str) -> ModelEntry:
    return catalogue.cached().require(base).model_copy(update={"id": new_id})


def _model_pool(entries: list[ModelEntry]) -> ModelPool:
    pool = ModelPool(
        device="cpu",
        compute_type="int8",
        catalogue=Catalogue({e.id: e for e in entries}),
        models_dir=Path("/nonexistent"),
        budget=Budget(None),
        diarize_device="cuda",
    )
    pool.loadable = lambda: [e.id for e in entries]
    return pool


def test_the_daemon_primes_its_pools_models_and_stages() -> None:
    from specivo_speech.workers.daemon_main import prime_metrics

    entries = [
        _entry("whisper-base", "primed-whisper"),
        _entry("gigaam-v4-ctc", "primed-gigaam"),
        _entry("pyannote-community-1", "primed-diarizer"),
        _entry("silero-vad-v6", "primed-vad"),
    ]
    before = _samples()
    prime_metrics(pools.ALL, _model_pool(entries))
    inference = {"type": "transcription", "pool": "inference"}
    expected = [
        _key("speech_jobs_finished_total", status="succeeded", **inference),
        _key("speech_jobs_finished_total", status="cancelled", type="edit", pool="media"),
        _key("speech_job_failures_total", code="transcription_failed", outcome="retry", **inference),
        _key("speech_job_failures_total", code="no_speech", outcome="failed", **inference),
        _key("speech_job_failures_total", code="worker_crashed", outcome="failed", **inference),
        _key("speech_job_failures_total", code="media_failed", outcome="retry", type="conversion", pool="media"),
        _key("speech_job_failures_total", code="no_audio_stream", outcome="failed", type="transcription", pool="media"),
        _key("speech_job_queue_wait_seconds_count", **inference),
        _key("speech_job_duration_seconds_count", type="conversion", pool="media"),
        _key("speech_job_claims_total", pool="media", aged="true"),
        _key("speech_job_handbacks_total", pool="inference"),
        _key("speech_job_lease_losses_total", pool="media"),
        _key("speech_job_retries_total", pool="inference"),
        _key("speech_stage_rtf_count", stage="recognition", model="primed-whisper", device="cpu"),
        _key("speech_stage_rtf_count", stage="language_id", model="primed-whisper", device="cpu"),
        _key("speech_stage_duration_seconds_count", stage="recognition", model="primed-gigaam", device="cpu"),
        _key("speech_stage_duration_seconds_count", stage="diarization", model="primed-diarizer", device="cpu"),
        _key("speech_stage_duration_seconds_count", stage="vad", model="primed-vad", device="cpu"),
        _key("speech_model_load_seconds_count", model="primed-diarizer", device="cuda"),
        _key("speech_model_load_seconds_count", model="primed-gigaam", device="cpu"),
        _key(
            "speech_audio_seconds_processed_total",
            kind="transcription",
            model="primed-gigaam",
            location="local",
            tenant="",
        ),
        _key("speech_audio_seconds_processed_total", kind="edit", model="", location="local", tenant=""),
        _key("speech_media_seconds_total", type="prepare", tenant=""),
        _key("speech_media_tool_runs_total", operation="ffmpeg", result="crash"),
    ]
    _assert_primed(before, expected)
    after = _samples()
    # what cannot occur is not primed: a conversion in the inference pool, language detection by GigaAM
    assert _key("speech_jobs_finished_total", status="succeeded", type="conversion", pool="inference") not in after
    assert _key("speech_stage_rtf_count", stage="language_id", model="primed-gigaam", device="cpu") not in after
    assert (
        _key(
            "speech_audio_seconds_processed_total",
            kind="transcription",
            model="primed-vad",
            location="local",
            tenant="",
        )
        not in after
    )


def test_an_inference_only_daemon_primes_no_media_series(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo_speech.media import runner as media_runner
    from specivo_speech.workers.daemon_main import prime_metrics

    calls: list[str] = []
    monkeypatch.setattr(media_runner, "prime_metrics", lambda: calls.append("media"))
    prime_metrics((pools.INFERENCE,), _model_pool([_entry("whisper-base", "inference-only-whisper")]))
    after = _samples()
    assert _key("speech_job_claims_total", pool="inference", aged="false") in after
    assert _key("speech_stage_rtf_count", stage="recognition", model="inference-only-whisper", device="cpu") in after
    assert calls == []


def test_the_tenant_label_leaves_the_per_tenant_series_unprimed() -> None:
    metrics.configure(tenant_label=True)
    try:
        metrics.prime_audio("transcription", ["tenant-label-model"])
        metrics.prime_media_seconds(["tenant-label-type"])
    finally:
        metrics.configure(tenant_label=False)
    names = {(name, labels) for name, labels in _samples()}
    assert not any(("model", "tenant-label-model") in labels for _name, labels in names)
    assert not any(("type", "tenant-label-type") in labels for _name, labels in names)


# -- the housekeeper -----------------------------------------------------------------


def test_the_housekeeper_primes_its_deliveries_and_deletions() -> None:
    from specivo_speech.housekeeper.main import prime_metrics

    before = _samples()
    prime_metrics(webhooks=True)
    expected = [
        _key("speech_webhook_deliveries_total", result=result) for result in ("delivered", "retry", "failed")
    ] + [_key("speech_retention_deleted_total", kind=kind) for kind in ("files", "usage_records", "blobs_removed")]
    expected += [_key("speech_webhook_suspended", kind=kind) for kind in ("deliveries", "events")]
    after = _samples()
    assert all(s in after for s in expected), [s for s in expected if s not in after]
    assert all(after[s] == before.get(s, 0) for s in expected)


def test_lease_recovery_series_cover_every_pool() -> None:
    """Every daemon recovers the jobs of every pool, so an inference-only daemon primes the
    media pool's lease series too."""
    from specivo_speech.workers.daemon_main import prime_metrics

    prime_metrics((pools.INFERENCE,), None)
    after = _samples()
    media = {"type": "conversion", "pool": "media"}
    assert _key("speech_job_lease_losses_total", pool="media") in after
    assert _key("speech_jobs_finished_total", status="failed", **media) in after
    assert _key("speech_jobs_finished_total", status="cancelled", **media) in after
    assert _key("speech_job_failures_total", code="worker_crashed", outcome="failed", **media) in after


def test_other_inference_pools_are_primed_like_the_built_in_one() -> None:
    """The API with ``INFERENCE_POOLS=api_gpu``, a daemon with ``WORKER_POOLS=daemon_gpu``."""
    from specivo_speech.api.main import app
    from specivo_speech.api.main import prime_metrics as prime_api
    from specivo_speech.workers.daemon_main import prime_metrics as prime_daemon

    prime_api(app, ("api_gpu",))
    prime_daemon(("daemon_gpu",), None)
    after = _samples()
    ours = {"type": "transcription", "pool": "daemon_gpu"}
    assert _key("speech_jobs_submitted_total", type="transcription", pool="api_gpu") in after
    assert _key("speech_jobs_finished_total", status="succeeded", **ours) in after
    assert _key("speech_job_failures_total", code="worker_crashed", outcome="failed", **ours) in after
    assert _key("speech_job_lease_losses_total", pool="daemon_gpu") in after


def test_known_failures_are_primed_with_the_outcomes_they_have() -> None:
    """The primed outcomes follow ``is_retryable``: a missing model is retried, a vanished
    source fails the job; the media pool loads no model."""
    from specivo_speech.core.errors import SourceMissing
    from specivo_speech.core.models_dir import ModelNotInstalled
    from specivo_speech.queue.failures import _known_failures, is_retryable
    from specivo_speech.queue.primed import failure_outcomes

    inference = failure_outcomes(pools.INFERENCE)
    for cls, code, _message in _known_failures():
        outcomes = inference[code]
        assert "failed" in outcomes and ("retry" in outcomes or not is_retryable(cls.__new__(cls))), code
    assert inference["model_not_installed"] == ("retry", "failed")
    assert not is_retryable(SourceMissing("gone")) and inference["source_missing"] == ("failed",)
    assert is_retryable(ModelNotInstalled("missing"))
    assert "model_not_installed" not in failure_outcomes(pools.MEDIA)
    assert failure_outcomes(pools.MEDIA)["media_failed"] == ("retry", "failed")


def test_a_transcription_succeeds_only_in_its_last_pool() -> None:
    from specivo_speech.queue import primed

    assert "succeeded" not in primed._endings(pools.TRANSCRIPTION, pools.MEDIA)
    assert "succeeded" in primed._endings(pools.TRANSCRIPTION, pools.INFERENCE)
    assert "succeeded" in primed._endings(pools.CONVERSION, pools.MEDIA)


def test_error_answers_are_counted_but_not_timed() -> None:
    app = http.SpeechAPI()

    @app.get("/untimed/{item_id}", responses={404: {"description": "Unknown id."}})
    async def item(item_id: str) -> dict[str, str]:
        return {"id": item_id}

    observe.prime(app)
    after = _samples()
    labels = {"route": "/untimed/{item_id}", "method": "GET"}
    assert _key("speech_http_requests_total", status="404", **labels) in after
    assert _key("speech_http_request_seconds_count", status="200", **labels) in after
    assert _key("speech_http_request_seconds_count", status="404", **labels) not in after


def test_the_housekeeper_primes_before_its_loops_start(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from specivo_speech.core.settings import HousekeeperSettings
    from specivo_speech.housekeeper import main as housekeeper

    order: list[str] = []
    monkeypatch.setattr(housekeeper, "prime_metrics", lambda **_: order.append("prime"))

    class Loop:
        def start(self) -> Loop:
            order.append("start")
            return self

        def stop(self, _secs: float) -> None:
            pass

    monkeypatch.setattr(housekeeper, "_retention_sweep", lambda *a, **k: Loop())
    monkeypatch.setattr(housekeeper, "_blob_sweep", lambda *a, **k: None)
    monkeypatch.setattr(housekeeper, "_register", lambda: None)
    monkeypatch.setattr(housekeeper, "_set_state", lambda *a: None)
    monkeypatch.setattr(housekeeper, "QueueGauges", lambda *a: type("G", (), {"refresh": lambda self: None})())
    monkeypatch.setattr("specivo_speech.store.migrate.wait_for_schema", lambda *a: True)
    monkeypatch.setattr("specivo_speech.blob.factory.open_store", lambda settings: None)
    monkeypatch.setattr("specivo_speech.store.engine.dispose_sync", lambda: None)
    stop = threading.Event()
    stop.set()
    settings = HousekeeperSettings().model_copy(update={"webhook_delivery_enabled": False})
    monkeypatch.setattr(type(settings), "require_database_password", lambda self: None)
    housekeeper.run(settings, stop)
    assert order[:2] == ["prime", "start"]


# -- one event moves a primed series from 0 to 1 -------------------------------------


async def test_the_first_request_moves_its_primed_series_from_0_to_1() -> None:
    app = http.SpeechAPI()
    http.install(app)

    @app.get("/primed/{item_id}")
    async def item(item_id: str) -> dict[str, str]:
        return {"id": item_id}

    observe.prime(app)
    labels = {"route": "/primed/{item_id}", "method": "GET", "status": "200"}
    assert metrics.REGISTRY.get_sample_value("speech_http_requests_total", labels) == 0
    assert metrics.REGISTRY.get_sample_value("speech_http_request_seconds_count", labels) == 0
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/primed/abc")).status_code == 200
    assert metrics.REGISTRY.get_sample_value("speech_http_requests_total", labels) == 1
    assert metrics.REGISTRY.get_sample_value("speech_http_request_seconds_count", labels) == 1


def test_the_first_stage_moves_its_primed_histogram_from_0_to_1() -> None:
    entry = _entry("whisper-base", "first-stage-whisper")
    stage_runner.prime_metrics([entry], "cpu")
    labels = {"stage": "recognition", "model": entry.id, "device": "cpu"}
    assert metrics.REGISTRY.get_sample_value("speech_stage_rtf_count", labels) == 0
    stage_runner._observe_speed(("recognition", entry.id, "cpu"), 1.0, 10_000)
    assert metrics.REGISTRY.get_sample_value("speech_stage_rtf_count", labels) == 1
    assert metrics.REGISTRY.get_sample_value("speech_stage_rtf_bucket", {**labels, "le": "0.1"}) == 1


# -- the label values come from what the code emits ---------------------------------


def test_the_job_types_and_kinds_have_their_pools_and_stages() -> None:
    assert set(pools.JOB_TYPE_POOLS) == {t.value for t in JobType}
    assert set(stage_runner._KIND_STAGES) == set(typing.get_args(Kind))

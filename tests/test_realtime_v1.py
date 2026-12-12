"""``/v1/recognize`` on the new base: the ``/v1`` key check and error body, readiness of the
pinned models, routing between several pinned models, and usage records.

The pinned models are real catalogue entries loaded through the model pool with the real
stage adapters (GigaAM and Whisper) on fake backends; decoding (ffmpeg), keys and usage
(PostgreSQL) and the HTTP layer are real.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pytest
from sqlalchemy import select

from specivo_speech.core import keys
from specivo_speech.core.settings import ConfigurationError, RealtimeSettings, get_settings
from specivo_speech.engines import pool as pool_mod
from specivo_speech.engines.gigaam_asr import _W, GigaAMRecognizer
from specivo_speech.engines.whisper import WhisperRecognizer
from specivo_speech.realtime import pinned as pinned_mod
from specivo_speech.realtime.main import DATABASE_READY, create_app
from specivo_speech.store import engine as store_engine
from specivo_speech.store import guard
from specivo_speech.store.engine import begin as begin_db
from specivo_speech.store.tables import usage_records
from tests.conftest import Tenant, get_test_settings
from tests.test_realtime import (
    URL,
    FakeRecognizer,
    _assert_error,
    _client,
    _h,
    _make,
    _restrict,
    _wav,
    create_key,
)


@pytest.fixture
def recognize_key(north: Tenant) -> str:
    return create_key(north, "phone", ["recognize"])


def _assert_v1_error(resp, status: int, code: str, *, retryable: bool = False) -> dict[str, Any]:
    """The one ``/v1`` error body, with its headers."""
    _assert_error(resp, status, code)
    error = resp.json()["error"]
    assert set(error) >= {"code", "message", "retryable", "details", "fields"}
    assert error["retryable"] is retryable
    assert resp.headers["X-Request-Id"] == resp.json()["request_id"]
    if resp.request.url.path.startswith("/v1/"):
        assert resp.headers["Cache-Control"] == "no-store"
    assert "Deprecation" not in resp.headers
    return error


# --- the /v1 key check and error body ----------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/api/v1/recognize"), ("GET", "/api/v1/recognize/health"), ("GET", "/api/v1/recognize/status")],
)
async def test_the_0_1_0_routes_are_gone(db, recognize_key, method, path):
    """Removed in 0.3.0: 404 in the ``/v1`` body, whatever the key."""
    app, _ = _make(db)
    async with _client(app) as c:
        resp = await c.request(method, path, content=_wav(), headers=_h(recognize_key))
    _assert_v1_error(resp, 404, "not_found")


async def test_key_refusals_in_the_v1_order_and_body(db, north, recognize_key):
    batch = create_key(north, "uploader", ["batch"])
    app, _ = _make(db)
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav(), headers={"Content-Type": "audio/wav"})
        _assert_v1_error(resp, 401, "unauthorized")
        assert resp.headers["WWW-Authenticate"] == "Bearer"
        error = _assert_v1_error(await c.post(URL, content=_wav(), headers=_h(batch)), 403, "insufficient_scope")
        assert error["details"] == {"required_scope": "recognize"}

        _restrict(recognize_key, allowed_cidrs=["192.0.2.0/24"])
        error = _assert_v1_error(
            await c.post(URL, content=_wav(), headers=_h(recognize_key)), 403, "address_not_allowed"
        )
        assert "192.0.2" not in str(error)  # the networks are never echoed

        # The networks come before the rate limits, the rate limits before the scope.
        _restrict(batch, allowed_cidrs=["192.0.2.0/24"], rate_limits={"requests_per_minute": 60})
        _assert_v1_error(await c.post(URL, content=_wav(), headers=_h(batch)), 403, "address_not_allowed")
        _restrict(batch, allowed_cidrs=None, rate_limits={"requests_per_minute": 1})
        _assert_v1_error(await c.post(URL, content=_wav(), headers=_h(batch)), 403, "insufficient_scope")
        _assert_v1_error(await c.post(URL, content=_wav(), headers=_h(batch)), 429, "rate_limited", retryable=True)

        _restrict(recognize_key, allowed_cidrs=None, local_only=True)
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 200
        forwarded = _h(recognize_key, **{"X-Forwarded-For": "127.0.0.1"})
        _assert_v1_error(await c.post(URL, content=_wav(), headers=forwarded), 403, "address_not_allowed")


async def test_a_key_out_of_its_rate_limit_is_refused_again_without_a_lookup(db, recognize_key, monkeypatch):
    from specivo_speech.api.v1 import security

    app, _ = _make(db)
    _restrict(recognize_key, rate_limits={"requests_per_minute": 1})
    async with _client(app) as c:
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 200
        first = await c.post(URL, content=_wav(), headers=_h(recognize_key))
        monkeypatch.setattr(security, "authenticate", None)  # a lookup would fail
        again = await c.post(URL, content=_wav(), headers=_h(recognize_key))
    for resp in (first, again):
        _assert_v1_error(resp, 429, "rate_limited", retryable=True)
        assert 55 <= int(resp.headers["Retry-After"]) <= 60
        assert resp.headers["RateLimit"].startswith('"key";r=0;')


async def test_the_daily_recognize_quota(db, north, recognize_key):
    from specivo_speech.store.repos import tenants, usage

    with begin_db() as conn:
        tenants.set_quota(conn, north.id, "recognize_seconds_per_day", 2)
    app, _ = _make(db, FakeRecognizer())
    async with _client(app) as c:
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 200
        with begin_db(north.context) as conn:
            usage.add(conn, north.context, usage.Usage(kind="recognize", audio_ms=2000))
        resp = await c.post(URL, content=_wav(), headers=_h(recognize_key))
        error = _assert_v1_error(resp, 429, "quota_exceeded", retryable=True)
        assert error["details"]["quota"] == "recognize_seconds_per_day"
        assert 1 <= int(resp.headers["Retry-After"]) <= 86400


async def test_refusals_before_the_model_never_reach_it(db, recognize_key):
    rec = FakeRecognizer()
    app, _ = _make(db, rec)
    async with _client(app) as c:
        await c.post(URL, content=_wav(), headers={"Content-Type": "audio/wav"})
        await c.post(URL, content=_wav(), headers=_h(keys.generate_key()))
    assert rec.calls == 0


async def test_busy_and_deadline_are_retryable_v1_errors(db, recognize_key):
    app, _ = _make(db, FakeRecognizer(delay=0.4), max_waiting=0)
    async with _client(app) as c:
        first, second = await asyncio.gather(
            c.post(URL, content=_wav(), headers=_h(recognize_key)),
            c.post(URL, content=_wav(), headers=_h(recognize_key)),
        )
    busy = next(r for r in (first, second) if r.status_code == 503)
    _assert_v1_error(busy, 503, "busy", retryable=True)
    assert busy.headers["Retry-After"] == "1"

    app, _ = _make(db, FakeRecognizer(delay=0.5), deadline_secs=0.2)
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav(), headers=_h(recognize_key))
        await asyncio.sleep(0.4)
    _assert_v1_error(resp, 504, "deadline_exceeded", retryable=True)


async def test_a_body_that_arrives_too_slowly_or_too_many_bodies_at_once(db, recognize_key):
    app, _ = _make(db, deadline_secs=0.3)
    wav = _wav()

    async def drip():
        yield wav[:100]
        await asyncio.sleep(1.0)
        yield wav[100:]

    async with _client(app) as c:
        slow = await c.post(URL, content=drip(), headers=_h(recognize_key))
        app.state.body_slots = asyncio.Semaphore(0)  # every body slot taken
        full = await c.post(URL, content=wav, headers=_h(recognize_key))
    _assert_v1_error(slow, 408, "request_timeout", retryable=True)
    assert slow.headers["Connection"] == "close"
    _assert_v1_error(full, 503, "busy", retryable=True)


async def test_body_errors_use_the_v1_body(db, recognize_key):
    app, _ = _make(db, max_bytes=10_000)
    async with _client(app) as c:
        _assert_v1_error(await c.post(URL, content=b"not audio", headers=_h(recognize_key)), 400, "bad_audio")
        _assert_v1_error(
            await c.post(URL, content=b"hello", headers=_h(recognize_key, "text/plain")), 415, "unsupported_media_type"
        )
        _assert_v1_error(await c.post(URL, content=_wav(seconds=2), headers=_h(recognize_key)), 413, "too_large")
        error = _assert_v1_error(
            await c.post(f"{URL}?words=maybe&extra=1", content=_wav(), headers=_h(recognize_key)), 422, "invalid_params"
        )
    assert {(f["location"], f["field"]) for f in error["fields"]} == {("query", "words"), ("query", "extra")}


# --- pinned models through the pool ---------------------------------------------------


@dataclass
class FakeBackends:
    """Fake GigaAM and Whisper backends: what the real adapters load in tests."""

    whisper_gate: threading.Event = field(default_factory=threading.Event)
    whisper_loading: threading.Event = field(default_factory=threading.Event)
    whisper_fails: bool = False
    calls: list[tuple[str, str | None]] = field(default_factory=list)
    detections: int = 0
    # set: every detection after the first says English
    english_after_first: bool = False

    def gigaam(self, model: Any, device: str) -> Any:
        backends = self

        class Model:
            def recognize(self, pcms, word_timestamps):
                backends.calls.append(("gigaam-v4-ctc", "ru"))
                words = [_W("Hello", 0.1, 0.4), _W("there.", 0.5, 0.9)]
                return [{"e2e": ("Hello there.", words), "raw": ("hello there", words)} for _ in pcms]

        return Model()

    def whisper(self, model: Any, device: str, compute_type: str) -> Any:
        self.whisper_loading.set()
        if not self.whisper_gate.wait(10):
            raise TimeoutError("the test never let the Whisper model load")
        if self.whisper_fails:
            raise RuntimeError("weights missing at a private path")
        backends = self

        class Model:
            def languages(self, pcm):
                backends.detections += 1
                if backends.english_after_first and backends.detections > 1:
                    return [("en", 0.9), ("th", 0.1)]
                return [("th", 0.9), ("en", 0.1)]

            def transcribe(self, pcms, language):
                backends.calls.append(("whisper-base", language))
                return [f" Spoken {language}  text. " for _ in pcms]

        return Model()


@pytest.fixture
def backends(monkeypatch: pytest.MonkeyPatch) -> FakeBackends:
    fake = FakeBackends()
    monkeypatch.setitem(pool_mod.ADAPTERS, "gigaam", lambda: GigaAMRecognizer(backend=fake.gigaam))
    monkeypatch.setitem(pool_mod.ADAPTERS, "faster-whisper", lambda: WhisperRecognizer(backend=fake.whisper))
    # Every entry counts as installed: the backends are fakes.
    monkeypatch.setattr(
        "specivo_speech.registry.installed.loadable_ids", lambda cat, models_dir, devices: [e.id for e in cat]
    )
    return fake


def _pinned_app(**cfg: Any):
    settings = RealtimeSettings().model_copy(
        update={"models": "gigaam-v4-ctc,whisper-base", "keepwarm_secs": 0, "max_waiting": 2, **cfg}
    )
    models = pinned_mod.build(settings)
    app = create_app(models=models, settings=settings)
    app.dependency_overrides[get_settings] = get_test_settings
    return app, models


async def _until(predicate, secs: float = 10.0) -> None:
    deadline = time.monotonic() + secs
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.02)


def test_the_pinned_models_come_from_the_setting_in_order():
    assert RealtimeSettings().pinned_model_ids() == ("gigaam-v4-ctc",)
    assert RealtimeSettings(REALTIME_MODEL="whisper-base").pinned_model_ids() == ("whisper-base",)
    both = RealtimeSettings(REALTIME_MODELS=" whisper-base, gigaam-v4-ctc,whisper-base", REALTIME_MODEL="x")
    assert both.pinned_model_ids() == ("whisper-base", "gigaam-v4-ctc")
    with pytest.raises(ConfigurationError):
        RealtimeSettings(REALTIME_MODELS=",".join(f"m{i}" for i in range(9)))


def test_a_model_not_allowed_on_this_path_stops_the_start():
    settings = RealtimeSettings(REALTIME_MODELS="gigaam-v4-ctc,whisper-large-v3")
    with pytest.raises(ValueError, match="not allowed for recognize"):
        pinned_mod.build(settings)


async def test_readyz_is_false_until_every_pinned_model_is_loaded(db, recognize_key, backends):
    app, models = _pinned_app()
    async with _client(app) as c:
        _assert_v1_error(await c.get("/readyz"), 503, "not_ready", retryable=True)
        loader = asyncio.create_task(asyncio.to_thread(models.load_and_warm_up))
        # GigaAM has loaded; Whisper's load waits for the test.
        await _until(backends.whisper_loading.is_set)
        assert not models.ready
        _assert_v1_error(await c.get("/readyz"), 503, "not_ready", retryable=True)
        _assert_v1_error(await c.post(URL, content=_wav(), headers=_h(recognize_key)), 503, "not_ready", retryable=True)
        assert (await c.get("/healthz")).status_code == 200
        backends.whisper_gate.set()
        await loader
        assert models.ready and models.load_error is None
        DATABASE_READY.clear()
        assert (await c.get("/readyz")).json() == {"status": "ready"}


async def test_a_pinned_model_that_fails_to_load_keeps_the_worker_not_ready(db, recognize_key, backends):
    backends.whisper_fails = True
    backends.whisper_gate.set()
    app, models = _pinned_app()
    async with _client(app) as c:
        await asyncio.to_thread(models.load_and_warm_up)
        resp = await c.get("/readyz")
    _assert_v1_error(resp, 503, "not_ready", retryable=True)
    assert "private path" not in resp.text
    assert "RuntimeError" in (models.load_error or "")


async def test_pinned_models_that_do_not_fit_the_budget_stop_the_load(db, backends):
    backends.whisper_gate.set()
    app, models = _pinned_app(memory_budget_mb=2500)  # GigaAM 1900 + Whisper base 1500 MB
    await asyncio.to_thread(models.load_and_warm_up)
    assert not models.ready
    assert models.load_error is not None and models.load_error.startswith("ModelDoesNotFit")


async def test_readyz_is_false_when_the_database_does_not_answer(db, monkeypatch):
    app, _ = _make(db)

    async def down() -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(store_engine, "ping", down)
    async with _client(app) as c:
        _assert_v1_error(await c.get("/readyz"), 503, "not_ready", retryable=True)


async def test_requests_are_routed_between_two_pinned_models(db, recognize_key, backends):
    backends.whisper_gate.set()
    app, models = _pinned_app()
    await asyncio.to_thread(models.load_and_warm_up)
    backends.calls.clear()

    async def ask(query: str):
        return await c.post(f"{URL}{query}", content=_wav(), headers=_h(recognize_key))

    async with _client(app) as c:
        default = (await ask("")).json()
        russian = (await ask("?language=ru&words=true")).json()
        thai = (await ask("?language=th&words=true")).json()
        detected = (await ask("?model=whisper-base")).json()
        english = (await ask("?model=whisper-base&language=en-GB")).json()
        not_loaded = await ask("?model=whisper-small")
        uncovered = await ask("?model=gigaam-v4-ctc&language=th")
        nowhere = await ask("?language=xx")

    # Without model or language: the first pinned model.
    assert default["model"] == "gigaam-v4-ctc" and default["language"] == "ru"
    assert default["text"] == "Hello there." and default["text_raw"] == "hello there"
    # By language: the pinned model that covers it.
    assert russian["model"] == "gigaam-v4-ctc" and [w["w"] for w in russian["words"]] == ["Hello", "there."]
    assert thai["model"] == "whisper-base" and thai["language"] == "th"
    assert thai["text"] == "Spoken th text." and thai["text_raw"] is None
    assert thai["words"] is None  # Whisper gives no word times
    # A detecting model without a language detects it.
    assert detected["model"] == "whisper-base" and detected["language"] == "th"
    # A regional code reaches Whisper as its primary subtag; the answer keeps it.
    assert english["language"] == "en-GB" and english["text"] == "Spoken en text."
    assert backends.calls == [
        ("gigaam-v4-ctc", "ru"),
        ("gigaam-v4-ctc", "ru"),
        ("whisper-base", "th"),
        ("whisper-base", "th"),
        ("whisper-base", "en"),
    ]
    error = _assert_v1_error(not_loaded, 409, "model_not_loaded")
    assert error["details"] == {"pinned": ["gigaam-v4-ctc", "whisper-base"]}
    assert "whisper-small" not in error["message"]  # the value sent is never echoed
    assert _assert_v1_error(uncovered, 422, "unsupported_language")["details"] == {"supported": ["ru"]}
    assert "th" in _assert_v1_error(nowhere, 422, "unsupported_language")["details"]["supported"]


async def test_each_pinned_model_has_its_own_gate(db, recognize_key, backends):
    """A slow recognition on one model does not make the other one busy."""
    backends.whisper_gate.set()
    app, models = _pinned_app(max_waiting=0)
    await asyncio.to_thread(models.load_and_warm_up)
    gigaam = models.services["gigaam-v4-ctc"]
    await gigaam.gate.acquire(asyncio.get_running_loop().time() + 1)  # a long Russian phrase runs
    try:
        async with _client(app) as c:
            busy = await c.post(f"{URL}?language=ru", content=_wav(), headers=_h(recognize_key))
            thai = await c.post(f"{URL}?language=th", content=_wav(), headers=_h(recognize_key))
    finally:
        gigaam.gate.release()
    _assert_v1_error(busy, 503, "busy", retryable=True)
    assert thai.status_code == 200 and thai.json()["model"] == "whisper-base"


def test_a_long_phrase_keeps_the_language_detected_in_its_first_window(backends):
    """Windows after the first are decoded in the language the first one was detected in."""
    backends.whisper_gate.set()
    settings = RealtimeSettings().model_copy(update={"models": "whisper-base"})
    models = pinned_mod.build(settings)
    models.load_and_warm_up()
    backends.calls.clear()
    backends.detections = 0
    backends.english_after_first = True
    service = models.services["whisper-base"]
    rng = np.random.default_rng(5)
    pcm = (0.1 * rng.standard_normal(16000 * 40)).astype(np.float32)
    result = service.recognize_windows(pcm, False)
    assert result.language == "th"
    assert [language for _, language in backends.calls] == ["th", "th"]
    assert backends.detections == 1


# --- usage records ------------------------------------------------------------------


def _usage_rows() -> list[Any]:
    with guard.unguarded(), begin_db() as conn:
        return list(conn.execute(select(usage_records).order_by(usage_records.c.id)))


async def test_each_answered_call_writes_one_usage_record(db, north, recognize_key):
    app, _ = _make(db)
    async with _client(app) as c:
        ok = await c.post(URL, content=_wav(seconds=2), headers=_h(recognize_key))
        silent = await c.post(URL, content=_wav(seconds=1, amplitude=0.0), headers=_h(recognize_key))
        await c.post(URL, content=b"not audio", headers=_h(recognize_key))
        await c.post(URL, content=_wav(), headers={"Content-Type": "audio/wav"})
    assert ok.status_code == silent.status_code == 200
    rows = _usage_rows()
    assert [(r.kind, r.model_id, r.audio_ms) for r in rows] == [
        ("recognize", "gigaam-v4-ctc", 2000),
        ("recognize", "gigaam-v4-ctc", 1000),
    ]
    [key_row] = {r.key_id for r in rows}
    assert key_row is not None
    assert all(r.tenant_id == north.id and r.job_id is None and r.device == "cpu" for r in rows)
    assert rows[1].compute_ms == 0  # silence: the model never ran
    assert all(r.location == "local" and r.bytes_in is None for r in rows)


async def test_a_failed_usage_write_does_not_change_the_answer(db, recognize_key, monkeypatch, caplog):
    from specivo_speech.store.repos import usage

    def broken(*a: Any, **k: Any) -> None:
        raise RuntimeError("database gone")

    monkeypatch.setattr(usage, "add", broken)
    app, _ = _make(db)
    with caplog.at_level("WARNING", logger="realtime.usage"):
        async with _client(app) as c:
            resp = await c.post(URL, content=_wav(), headers=_h(recognize_key, **{"X-Request-Id": "rq-7"}))
    assert resp.status_code == 200
    assert "request rq-7: usage record not written: RuntimeError" in caplog.text
    assert _usage_rows() == []


class HeldRecognizer(FakeRecognizer):
    """Recognises only once the test lets it go: no timing races."""

    def __init__(self) -> None:
        super().__init__()
        self.started, self.release = threading.Event(), threading.Event()

    def recognize(self, pcm, word_timestamps, language=None):
        self.started.set()
        assert self.release.wait(10), "never released"
        return super().recognize(pcm, word_timestamps, language)


async def test_a_deadline_exceeded_call_writes_its_row_when_the_model_is_done(db, north, recognize_key):
    """504: the model went on after the answer, so the call has a row, written once the
    recognition ends, with the compute it really took (not the part before the answer)."""
    rec = HeldRecognizer()
    app, _ = _make(db, rec, deadline_secs=0.1)
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav(seconds=2), headers=_h(recognize_key))
        assert resp.status_code == 504
        await asyncio.sleep(0.3)
        rows_before = len(_usage_rows())
        rec.release.set()
        await _until(lambda: len(_usage_rows()) == 1, secs=5.0)
    assert rows_before == 0  # nothing while the model still runs
    rows = _usage_rows()
    assert [(r.kind, r.model_id, r.audio_ms) for r in rows] == [("recognize", "gigaam-v4-ctc", 2000)]
    assert all(r.tenant_id == north.id and r.compute_ms >= 300 for r in rows)


async def test_an_abandoned_recognition_writes_no_row_when_cancelled_or_closing(db, north, recognize_key):
    """A worker that stops: a cancelled recognition, or one ending after shutdown began,
    writes nothing (and opens no connection)."""
    from specivo_speech.api.auth import authenticate
    from specivo_speech.realtime import usage

    principal = await authenticate(recognize_key)
    assert principal is not None

    def usage_of(ms: int) -> usage.RecognizeUsage:
        return usage.RecognizeUsage(principal, "gigaam-v4-ctc", 1000, ms, "cpu", "rq-1")

    rows = usage.AbandonedRows()
    loop = asyncio.get_running_loop()
    cancelled: asyncio.Future[int] = loop.create_future()
    rows.record_when_done(cancelled, usage_of)
    cancelled.cancel()
    late: asyncio.Future[int] = loop.create_future()
    rows.record_when_done(late, usage_of)
    await rows.close()
    late.set_result(500)
    await asyncio.sleep(0.1)
    assert _usage_rows() == []

    other = usage.AbandonedRows()  # another app in the same process is not affected
    done: asyncio.Future[int] = loop.create_future()
    other.record_when_done(done, usage_of)
    done.set_result(500)
    await _until(lambda: len(_usage_rows()) == 1, secs=5.0)


async def test_a_call_refused_as_busy_writes_no_row(db, recognize_key):
    rec = HeldRecognizer()
    app, _ = _make(db, rec, max_waiting=0)
    async with _client(app) as c:
        first = asyncio.create_task(c.post(URL, content=_wav(), headers=_h(recognize_key)))
        await asyncio.to_thread(rec.started.wait, 5)
        busy = await c.post(URL, content=_wav(), headers=_h(recognize_key))
        rec.release.set()
        assert ((await first).status_code, busy.status_code) == (200, 503)
    await _until(lambda: len(_usage_rows()) >= 1, secs=5.0)
    await asyncio.sleep(0.1)
    assert len(_usage_rows()) == 1


async def test_no_free_database_connection_is_503_busy(db, recognize_key, monkeypatch):
    """A pool timeout is answered as busy, in the ``/v1`` error body."""
    from contextlib import asynccontextmanager

    from sqlalchemy.exc import TimeoutError as PoolTimeout

    from specivo_speech.api import auth

    @asynccontextmanager
    async def exhausted():
        raise PoolTimeout("QueuePool limit reached, connection timed out")
        yield  # pragma: no cover

    monkeypatch.setattr(auth, "aread", exhausted)
    app, _ = _make(db)
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav(), headers=_h(recognize_key))
    assert resp.status_code == 503
    assert set(resp.json()["error"]) == {"code", "message", "retryable", "details", "fields"}
    assert resp.json()["error"]["code"] == "busy"
    assert resp.headers["Retry-After"] == "5"


# -- keep-warm across pinned models ---------------------------------------------------


def _two_fake_models() -> tuple[Any, Any, Any]:
    from specivo_speech.realtime.service import RecognizeService, model_entry

    class WhisperFake(FakeRecognizer):
        model_id = "whisper-base"

    giga, whisper = RecognizeService(FakeRecognizer()), RecognizeService(WhisperFake())
    models = pinned_mod.PinnedModels([giga, whisper], [model_entry("gigaam-v4-ctc"), model_entry("whisper-base")])
    giga.mark_ready()
    whisper.mark_ready()
    return models, giga, whisper


async def test_keep_warm_waits_while_another_pinned_model_recognises():
    _, giga, whisper = _two_fake_models()
    await whisper.gate.acquire(asyncio.get_running_loop().time() + 1)
    try:
        assert await giga.keep_warm_once() is False
    finally:
        whisper.gate.release()
    assert await giga.keep_warm_once() is True
    assert giga.recognizer.calls == 1 and whisper.recognizer.calls == 0


async def test_keep_warm_rounds_of_pinned_models_are_staggered():
    models, giga, whisper = _two_fake_models()
    giga._last_used = whisper._last_used = time.monotonic() - 10  # both idle long ago
    task = models.keep_warm(1.0)
    try:
        await asyncio.sleep(0.35)
        first = (giga.recognizer.calls, whisper.recognizer.calls)
        await asyncio.sleep(0.6)
        second = (giga.recognizer.calls, whisper.recognizer.calls)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert first == (1, 0)  # the second model waits interval / 2
    assert second[1] == 1


async def test_silence_without_a_language_on_a_detecting_model_is_und(db, recognize_key, backends):
    backends.whisper_gate.set()
    app, models = _pinned_app()
    await asyncio.to_thread(models.load_and_warm_up)
    async with _client(app) as c:
        resp = await c.post(f"{URL}?model=whisper-base", content=_wav(amplitude=0.0), headers=_h(recognize_key))
    assert resp.status_code == 200, resp.text
    assert resp.json()["no_speech"] is True and resp.json()["language"] == "und"


async def test_keep_warm_decodes_of_pinned_models_never_overlap():
    models, giga, whisper = _two_fake_models()
    assert giga.keep_warm_decode_lock is whisper.keep_warm_decode_lock
    async with giga.keep_warm_decode_lock:  # another model's keep-warm is decoding
        assert await whisper._keep_warm_decode(asyncio.Semaphore(2)) == "skipped"

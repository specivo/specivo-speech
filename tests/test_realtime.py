"""Realtime recognize worker on ``/v1/recognize``: contract, errors, backpressure and statelessness.

The model is replaced by a fake recogniser; audio decoding (ffmpeg), keys (Postgres)
and the HTTP layer are real.
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import io
import subprocess
import tempfile
import threading
import time
import wave
from collections.abc import AsyncGenerator, Callable

import numpy as np
import pytest
from httpx import ASGITransport, AsyncClient

from specivo_speech.core import keys
from specivo_speech.core.settings import ConfigurationError, RealtimeSettings
from specivo_speech.realtime.main import create_app
from specivo_speech.realtime.service import Recognition, RecognizeService, Word, model_entry
from specivo_speech.store.engine import begin as begin_db
from tests.conftest import Tenant

URL = "/v1/recognize"


def _wav(seconds: float = 2.0, rate: int = 8000, amplitude: float = 0.3) -> bytes:
    t = np.arange(int(seconds * rate)) / rate
    samples = (amplitude * np.sin(2 * np.pi * 440 * t) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def _encode(wav: bytes, fmt: str) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", fmt, "pipe:1"], input=wav, capture_output=True, check=True
    ).stdout


class FakeRecognizer:
    model_id = "gigaam-v4-ctc"

    def __init__(self) -> None:
        self.calls = 0

    def load(self) -> None:
        pass

    def recognize(self, pcm, word_timestamps, language=None):
        self.calls += 1
        return Recognition(
            text="Find notes.",
            text_raw="find notes",
            words=[Word("Find", 0.32, 0.64), Word("notes.", 0.7, 1.2)],
            words_raw=[Word("find", 0.32, 0.64), Word("notes", 0.7, 1.1)],
        )


class HeldRecognizer(FakeRecognizer):
    """Recognises only once the test lets it go: no timing races."""

    def __init__(self) -> None:
        super().__init__()
        self.started, self.release = threading.Event(), threading.Event()

    def recognize(self, pcm, word_timestamps, language=None):
        self.started.set()
        assert self.release.wait(30), "never released"
        return super().recognize(pcm, word_timestamps, language)


async def _until(condition: Callable[[], bool], secs: float = 10.0) -> None:
    async with asyncio.timeout(secs):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture
def db_session(db):
    """The emptied test database (the name the tests below were written with)."""
    return db


@pytest.fixture
def pg(north: Tenant) -> Tenant:
    """The tenant whose keys the tests make."""
    return north


def create_key(tenant: Tenant, name: str, scopes: list[str]) -> str:
    from specivo_speech.store.engine import begin
    from specivo_speech.store.repos import keys as key_repo

    with begin() as conn:
        _, key = key_repo.create(conn, tenant.context, name=name, scopes=scopes)
    return key


@pytest.fixture
def recognize_key(pg: Tenant) -> str:
    return create_key(pg, "phone", ["recognize"])


def _make(db_session, recognizer=None, ready=True, **cfg):
    settings = RealtimeSettings().model_copy(update={"max_waiting": 2, "wait_secs": 2.0, "deadline_secs": 8.0, **cfg})
    service = RecognizeService(recognizer or FakeRecognizer(), settings.max_waiting, settings.wait_secs)
    if ready:
        service.mark_ready()
    app = create_app(service=service, settings=settings)
    return app, service


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _h(key: str, ctype: str = "audio/wav", **extra) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}", "Content-Type": ctype, **extra}


# --- happy paths ---------------------------------------------------------------


async def test_telephone_wav_returns_text(db_session, recognize_key):
    app, _ = _make(db_session)
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav(rate=8000), headers=_h(recognize_key))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["model"] == "gigaam-v4-ctc" and body["language"] == "ru"
    assert body["text"] == "Find notes." and body["text_raw"] == "find notes"
    assert body["audio"] == {"duration_ms": 2000, "sample_rate": 8000, "channels": 1, "resampled": True}
    assert body["no_speech"] is False
    assert body["words"] is None  # not asked for
    assert set(body["timings_ms"]) == {"decode", "wait", "inference", "total"}
    assert resp.headers["X-Request-Id"] == body["request_id"]


async def test_words_in_milliseconds_and_text_modes(db_session, recognize_key):
    app, _ = _make(db_session)
    async with _client(app) as c:
        both = (await c.post(f"{URL}?words=true", content=_wav(), headers=_h(recognize_key))).json()
        raw = (await c.post(f"{URL}?words=true&text=raw", content=_wav(), headers=_h(recognize_key))).json()
    assert both["words"][0] == {"w": "Find", "start_ms": 320, "end_ms": 640, "conf": None}
    assert raw["text"] is None and raw["text_raw"] == "find notes"
    assert raw["words"][1]["w"] == "notes"


@pytest.mark.parametrize("ctype,fmt", [("audio/mpeg", "mp3"), ("audio/ogg", "ogg"), ("audio/flac", "flac")])
async def test_other_documented_formats(db_session, recognize_key, ctype, fmt):
    app, _ = _make(db_session)
    async with _client(app) as c:
        resp = await c.post(URL, content=_encode(_wav(rate=16000), fmt), headers=_h(recognize_key, ctype))
    assert resp.status_code == 200, resp.text


async def test_multipart_file_field(db_session, recognize_key):
    app, _ = _make(db_session)
    async with _client(app) as c:
        resp = await c.post(
            URL, files={"file": ("p.wav", _wav(), "audio/wav")}, headers={"Authorization": f"Bearer {recognize_key}"}
        )
    assert resp.status_code == 200, resp.text


async def test_multipart_bodies_that_cost_more_than_their_size_are_refused(db_session, recognize_key):
    app, _ = _make(db_session)
    ctype = "multipart/form-data; boundary=XX"
    many_parts = b"--XX\r\nA: b\r\n\r\nx\r\n" * 20000 + b"--XX--\r\n"
    no_file = b'--XX\r\nContent-Disposition: form-data; name="other"\r\n\r\nabc\r\n--XX--\r\n'
    async with _client(app) as c:
        t0 = time.monotonic()
        _assert_error(await c.post(URL, content=many_parts, headers=_h(recognize_key, ctype)), 400, "bad_audio")
        assert time.monotonic() - t0 < 1.0
        _assert_error(await c.post(URL, content=no_file, headers=_h(recognize_key, ctype)), 400, "bad_audio")
        _assert_error(
            await c.post(URL, content=b"x", headers=_h(recognize_key, "multipart/form-data")), 400, "bad_audio"
        )


async def test_request_id_is_echoed(db_session, recognize_key):
    app, _ = _make(db_session)
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav(), headers=_h(recognize_key, **{"X-Request-Id": "abc-1"}))
    assert resp.json()["request_id"] == "abc-1" and resp.headers["X-Request-Id"] == "abc-1"


async def test_silence_is_no_speech_without_running_the_model(db_session, recognize_key):
    rec = FakeRecognizer()
    app, _ = _make(db_session, rec)
    async with _client(app) as c:
        body = (await c.post(URL, content=_wav(amplitude=0.0), headers=_h(recognize_key))).json()
    assert body["no_speech"] is True and body["text"] == "" and rec.calls == 0


# --- documented errors -----------------------------------------------------------


def _assert_error(resp, status: int, code: str) -> None:
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert body["error"]["code"] == code and body["error"]["message"]
    assert body["request_id"]


async def test_missing_and_wrong_scope_keys(db_session, pg):
    batch = create_key(pg, "uploader", ["batch"])
    app, _ = _make(db_session)
    async with _client(app) as c:
        _assert_error(await c.post(URL, content=_wav(), headers={"Content-Type": "audio/wav"}), 401, "unauthorized")
        _assert_error(await c.post(URL, content=_wav(), headers=_h(keys.generate_key())), 401, "unauthorized")
        resp = await c.post(URL, content=_wav(), headers=_h(batch))
        _assert_error(resp, 403, "insufficient_scope")
        assert resp.json()["error"]["details"] == {"required_scope": "recognize"}
        # a token that is not a stored key (the old shared-key default) is refused
        _assert_error(await c.post(URL, content=_wav(), headers=_h("dev-api-key")), 401, "unauthorized")
        # the admin scope carries every scope
        admin = create_key(pg, "operator", ["admin"])
        assert (await c.post(URL, content=_wav(), headers=_h(admin))).status_code == 200


def _restrict(key: str, **values) -> None:
    from sqlalchemy import update

    from specivo_speech.store import guard
    from specivo_speech.store.tables import api_keys

    with guard.unguarded(), begin_db() as conn:
        conn.execute(update(api_keys).where(api_keys.c.prefix == keys.key_prefix(key)).values(**values))


async def test_a_key_restricted_to_other_networks_is_refused(db_session, recognize_key):
    """The realtime worker applies a key's restrictions like ``/v1`` does."""
    _restrict(recognize_key, allowed_cidrs=["192.0.2.0/24"])
    app, _ = _make(db_session)
    async with _client(app) as c:  # the test client's address is 127.0.0.1
        _assert_error(await c.post(URL, content=_wav(), headers=_h(recognize_key)), 403, "address_not_allowed")


async def test_a_local_only_key_through_a_proxy_is_refused(db_session, recognize_key):
    _restrict(recognize_key, local_only=True)
    app, _ = _make(db_session)
    async with _client(app) as c:
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 200
        forwarded = _h(recognize_key, **{"X-Forwarded-For": "127.0.0.1"})
        _assert_error(await c.post(URL, content=_wav(), headers=forwarded), 403, "address_not_allowed")


async def test_a_key_past_its_rate_limit_gets_429(db_session, recognize_key):
    _restrict(recognize_key, rate_limits={"requests_per_minute": 1})
    app, _ = _make(db_session)
    async with _client(app) as c:
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 200
        resp = await c.post(URL, content=_wav(), headers=_h(recognize_key))
        _assert_error(resp, 429, "rate_limited")
        assert int(resp.headers["Retry-After"]) >= 1


async def test_unsupported_media_type(db_session, recognize_key):
    app, _ = _make(db_session)
    async with _client(app) as c:
        _assert_error(
            await c.post(URL, content=b"hello", headers=_h(recognize_key, "text/plain")), 415, "unsupported_media_type"
        )


async def test_bad_audio(db_session, recognize_key):
    app, _ = _make(db_session)
    async with _client(app) as c:
        _assert_error(
            await c.post(URL, content=b"RIFF....not really a wav", headers=_h(recognize_key)), 400, "bad_audio"
        )
        _assert_error(await c.post(URL, content=b"", headers=_h(recognize_key)), 400, "bad_audio")


async def test_too_many_bytes(db_session, recognize_key):
    app, _ = _make(db_session, max_bytes=10_000)
    async with _client(app) as c:
        _assert_error(await c.post(URL, content=_wav(seconds=2), headers=_h(recognize_key)), 413, "too_large")


async def test_too_many_seconds(db_session, recognize_key):
    app, _ = _make(db_session, max_seconds=1.0)
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav(seconds=2), headers=_h(recognize_key))
    _assert_error(resp, 413, "too_large")
    assert "limit of 1s" in resp.json()["error"]["message"]


async def test_model_and_language_checks(db_session, recognize_key):
    app, _ = _make(db_session)
    async with _client(app) as c:
        _assert_error(
            await c.post(f"{URL}?model=whisper-small", content=_wav(), headers=_h(recognize_key)),
            409,
            "model_not_loaded",
        )
        # a catalogue model that can never be pinned here (no capability `recognize`)
        _assert_error(
            await c.post(f"{URL}?model=whisper-large-v3", content=_wav(), headers=_h(recognize_key)),
            422,
            "model_unavailable",
        )
        _assert_error(
            await c.post(f"{URL}?model=nope", content=_wav(), headers=_h(recognize_key)), 422, "model_unavailable"
        )
        _assert_error(
            await c.post(f"{URL}?language=th", content=_wav(), headers=_h(recognize_key)), 422, "unsupported_language"
        )
        _assert_error(
            await c.post(f"{URL}?language=not-a-code", content=_wav(), headers=_h(recognize_key)),
            422,
            "invalid_params",
        )
        _assert_error(
            await c.post(f"{URL}?unknown=1", content=_wav(), headers=_h(recognize_key)), 422, "invalid_params"
        )
        _assert_error(
            await c.post(f"{URL}?text=fancy", content=_wav(), headers=_h(recognize_key)), 422, "invalid_params"
        )
        ok = await c.post(f"{URL}?model=gigaam-v4-ctc&language=ru", content=_wav(), headers=_h(recognize_key))
        assert ok.status_code == 200


async def test_not_ready_until_warm_up(db_session, recognize_key):
    app, service = _make(db_session, ready=False)
    async with _client(app) as c:
        _assert_error(await c.get("/readyz"), 503, "not_ready")
        resp = await c.post(URL, content=_wav(), headers=_h(recognize_key))
        _assert_error(resp, 503, "not_ready")
        assert resp.headers["Retry-After"]
        service.load_and_warm_up()  # fake model: loads and warms up instantly
        ready = await c.get("/readyz")
    assert ready.status_code == 200 and ready.json() == {"status": "ready"}
    assert app.state.models.ids == ["gigaam-v4-ctc"]


async def test_busy_when_waiting_room_is_full(db_session, recognize_key):
    rec = HeldRecognizer()
    app, service = _make(db_session, rec, max_waiting=1, wait_secs=30.0, deadline_secs=30.0)
    async with _client(app) as c:
        running = asyncio.create_task(c.post(URL, content=_wav(), headers=_h(recognize_key)))
        await _until(lambda: service.gate.busy)
        waiting = asyncio.create_task(c.post(URL, content=_wav(), headers=_h(recognize_key)))
        await _until(lambda: service.gate.waiting == 1)
        for _ in range(2):
            r = await c.post(URL, content=_wav(), headers=_h(recognize_key))
            _assert_error(r, 503, "busy")
            assert r.headers["Retry-After"] == "1"
        rec.release.set()
        assert [(await r).status_code for r in (running, waiting)] == [200, 200]


async def test_busy_when_wait_is_too_long(db_session, recognize_key):
    rec = HeldRecognizer()
    app, _ = _make(db_session, rec, max_waiting=2, wait_secs=0.1, deadline_secs=30.0)
    async with _client(app) as c:
        first = asyncio.create_task(c.post(URL, content=_wav(), headers=_h(recognize_key)))
        await asyncio.to_thread(rec.started.wait, 10)
        _assert_error(await c.post(URL, content=_wav(), headers=_h(recognize_key)), 503, "busy")
        rec.release.set()
        assert (await first).status_code == 200


async def test_deadline_exceeded_then_model_is_free_again(db_session, recognize_key, decoded_before):
    rec = HeldRecognizer()
    app, service = _make(db_session, rec, deadline_secs=0.3)
    async with _client(app) as c:
        _assert_error(await c.post(URL, content=_wav(), headers=_h(recognize_key)), 504, "deadline_exceeded")
        assert service.gate.busy  # the abandoned recognition still runs in its thread
        rec.release.set()
        await _until(lambda: not service.gate.busy)
        app.state.settings = app.state.settings.model_copy(update={"deadline_secs": 30.0})
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 200
    assert service.gate.waiting == 0


# --- statelessness -----------------------------------------------------------------


async def test_recognize_writes_no_file(db_session, recognize_key, monkeypatch):
    """No code on the request path may open a file or create a temporary file."""
    opened: list[str] = []
    real_open = builtins.open

    def guarded_open(file, mode="r", *a, **k):
        if not isinstance(file, int) and any(m in mode for m in "wax+"):
            opened.append(str(file))
        return real_open(file, mode, *a, **k)

    def forbidden(*a, **k):
        opened.append("tempfile")
        raise AssertionError("temporary file created on the recognize path")

    app, _ = _make(db_session)
    async with _client(app) as c:
        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(io, "open", guarded_open)
        for name in (
            "NamedTemporaryFile",
            "TemporaryFile",
            "SpooledTemporaryFile",
            "TemporaryDirectory",
            "mkstemp",
            "mkdtemp",
        ):
            monkeypatch.setattr(tempfile, name, forbidden)
        r1 = await c.post(URL, content=_wav(seconds=10), headers=_h(recognize_key))
        r2 = await c.post(
            URL,
            files={"file": ("p.wav", _wav(seconds=10), "audio/wav")},
            headers={"Authorization": f"Bearer {recognize_key}"},
        )
    assert r1.status_code == 200 and r2.status_code == 200
    assert opened == []


async def test_decoding_is_capped_for_highly_compressed_audio():
    """10 minutes of silence compress to a small FLAC; decoding stops past the limit."""
    from specivo_speech.realtime import audio

    flac = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono", "-t", "600", "-f", "flac", "pipe:1"],
        capture_output=True,
        check=True,
    ).stdout
    assert len(flac) < 2 * 1024 * 1024
    decoded = audio.decode(flac, max_seconds=31)
    assert decoded.duration_ms <= 31_100


def test_playlist_formats_cannot_open_files_or_urls():
    """An HLS or concat playlist in the body must not make ffmpeg read anything else."""
    from specivo_speech.realtime import audio

    for body in (
        b"#EXTM3U\n#EXTINF:1,\nfile:///etc/hosts\n",
        b"ffconcat version 1.0\nfile '/etc/hosts'\n",
        b"#EXTM3U\n#EXTINF:1,\nhttp://127.0.0.1:9/x.wav\n",
    ):
        with pytest.raises(audio.BadAudio):
            audio.decode(body)


# --- configuration --------------------------------------------------------------


def test_limit_cannot_exceed_the_hard_maximum():
    with pytest.raises(ConfigurationError):
        RealtimeSettings(RECOGNIZE_MAX_SECONDS=61)


def test_only_recognize_capable_models_can_be_pinned():
    with pytest.raises(ValueError, match="not allowed for recognize"):
        model_entry("whisper-large-v3")
    assert model_entry("gigaam-v4-ctc").id == "gigaam-v4-ctc"
    assert model_entry("whisper-base").id == "whisper-base"


def test_warm_up_covers_lengths_word_modes_and_decode(monkeypatch):
    from specivo_speech.realtime import audio
    from specivo_speech.realtime import service as svc_mod

    seen = []

    class Recorder(FakeRecognizer):
        def recognize(self, pcm, word_timestamps, language=None):
            seen.append((round(len(pcm) / 16000, 1), word_timestamps))
            assert float(np.sqrt(np.mean(pcm**2))) > 0.01  # not silence
            return super().recognize(pcm, word_timestamps)

    decoded = []
    real_decode = audio.decode
    monkeypatch.setattr(audio, "decode", lambda data, *a, **k: decoded.append(1) or real_decode(data))

    svc = svc_mod.RecognizeService(Recorder(), max_seconds=10.0)
    svc.load_and_warm_up()

    assert svc.ready and decoded == [1]
    assert seen == [(2.0, False), (2.0, True), (8.0, False)]  # 20 s is beyond the limit


def test_warm_up_signal_is_deterministic():
    from specivo_speech.realtime.service import warm_up_signal

    a, b = warm_up_signal(2.0), warm_up_signal(2.0)
    assert a.dtype == np.float32 and len(a) == 32000 and np.array_equal(a, b)


# --- keep-warm -------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _keep_warm(service: RecognizeService, interval: float) -> AsyncGenerator[None]:
    task = asyncio.create_task(service.keep_warm(interval))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_keep_warm_runs_after_idle_interval(fake_clock, no_decode):
    rec = FakeRecognizer()
    service = RecognizeService(rec)
    service.mark_ready()
    async with _keep_warm(service, 60):
        await fake_clock.advance(59)
        assert rec.calls == 0
        await fake_clock.advance(1)
        assert rec.calls == 1 and service.idle_secs == 0
        await fake_clock.advance(3 * 60)
        assert rec.calls == 4  # one per idle interval


async def test_keep_warm_skipped_while_requests_keep_arriving(fake_clock, no_decode):
    rec = FakeRecognizer()
    service = RecognizeService(rec)
    service.mark_ready()
    loop = asyncio.get_running_loop()
    async with _keep_warm(service, 60):
        for _ in range(10):
            await service.recognize(np.zeros(16000, np.float32), False, loop.time() + 30)
            await fake_clock.advance(50)
        assert rec.calls == 10  # only the requests, no keep-warm
        await fake_clock.advance(10)
        assert rec.calls == 11  # idle for an interval since the last one


async def test_keep_warm_skips_when_gate_is_held():
    rec = FakeRecognizer()
    service = RecognizeService(rec)
    service.mark_ready()
    await service.gate.acquire(asyncio.get_running_loop().time() + 1)
    try:
        assert await service.keep_warm_once() is False
        assert service.gate.waiting == 0  # did not queue
    finally:
        service.gate.release()
    assert await service.keep_warm_once() is True
    assert rec.calls == 1


async def test_keep_warm_not_before_ready():
    rec = FakeRecognizer()
    service = RecognizeService(rec)
    assert await service.keep_warm_once() is False
    assert rec.calls == 0


async def test_request_during_keep_warm_still_succeeds(db_session, recognize_key):
    rec = HeldRecognizer()
    app, service = _make(db_session, rec, wait_secs=30.0, deadline_secs=30.0)
    async with _client(app) as c:
        warm = asyncio.create_task(service.keep_warm_once())
        await asyncio.to_thread(rec.started.wait, 10)  # keep-warm holds the model
        request = asyncio.create_task(c.post(URL, content=_wav(), headers=_h(recognize_key)))
        await _until(lambda: service.gate.waiting == 1)
        await asyncio.sleep(0.1)  # the request waits for at least this long
        rec.release.set()
        assert await warm is True
        resp = await request
    assert resp.status_code == 200
    assert resp.json()["timings_ms"]["wait"] >= 99
    assert rec.calls == 2


async def test_keep_warm_disabled_with_zero(db_session):
    from specivo_speech.realtime import service as svc_mod

    started = []
    app, service = _make(db_session, keepwarm_secs=0)
    monkey = svc_mod.RecognizeService.keep_warm
    try:
        svc_mod.RecognizeService.keep_warm = lambda self, i, *a: started.append(i) or asyncio.sleep(0)
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.05)  # the keep-warm task gets to start
    finally:
        svc_mod.RecognizeService.keep_warm = monkey
    assert started == []

    app, service = _make(db_session, keepwarm_secs=30)
    try:
        svc_mod.RecognizeService.keep_warm = lambda self, i, *a: started.append(i) or asyncio.sleep(0)
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.05)  # the keep-warm task gets to start
    finally:
        svc_mod.RecognizeService.keep_warm = monkey
    assert started == [30]


async def test_keep_warm_failure_does_not_stop_the_task(fake_clock, no_decode, caplog):
    class Flaky(FakeRecognizer):
        failed = False

        def recognize(self, pcm, word_timestamps, language=None):
            if not self.failed:
                self.failed = True
                raise RuntimeError("boom")
            return super().recognize(pcm, word_timestamps)

    rec = Flaky()
    service = RecognizeService(rec)
    service.mark_ready()
    with caplog.at_level("WARNING", logger="realtime.service"):
        async with _keep_warm(service, 60):
            await fake_clock.advance(60)
            assert rec.failed and rec.calls == 0
            assert "keep-warm recognition failed: RuntimeError" in caplog.text
            await fake_clock.advance(61)
            assert rec.calls == 1


async def test_probes_without_key_say_only_ok_and_ready(db_session):
    app, _ = _make(db_session)
    async with _client(app) as c:
        live = await c.get("/healthz")
        ready = await c.get("/readyz")
    assert live.status_code == 200 and live.json() == {"status": "ok"}
    assert ready.status_code == 200 and ready.json() == {"status": "ready"}


async def test_readyz_while_loading_hides_the_load_error(db_session):
    app, service = _make(db_session, ready=False)
    service.load_error = "RuntimeError: weights missing at a private path"
    async with _client(app) as c:
        live = await c.get("/healthz")
        resp = await c.get("/readyz")
    assert live.status_code == 200  # alive while loading
    _assert_error(resp, 503, "not_ready")
    assert resp.headers["Retry-After"]
    assert "private path" not in resp.text


# --- failure logs ------------------------------------------------------------------


def _failure_lines(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "realtime" and r.levelname == "WARNING" and "failed:" in r.getMessage()
    ]


async def test_failed_requests_are_logged_without_text(db_session, recognize_key, caplog):
    app, _ = _make(db_session)
    with caplog.at_level("WARNING"):
        async with _client(app) as c:
            await c.post(URL, content=_wav(), headers={"Content-Type": "audio/wav"})
            await c.post(URL, content=b"not audio", headers=_h(recognize_key))
            await c.post(URL, content=_wav(seconds=50), headers=_h(recognize_key))
    lines = _failure_lines(caplog)
    assert len(lines) == 3
    prefix = keys.key_prefix(recognize_key)
    assert "status=401 code=unauthorized key=- audio_ms=-" in lines[0]
    assert f"status=400 code=bad_audio key={prefix}" in lines[1]
    assert f"status=413 code=too_large key={prefix} audio_ms=" in lines[2]
    assert "decode=" in lines[2] and "total=" in lines[2]
    assert "notes" not in caplog.text.lower()


async def test_deadline_exceeded_logs_timings_and_the_abandoned_inference(
    db_session, recognize_key, decoded_before, caplog
):
    rec = HeldRecognizer()
    app, service = _make(db_session, rec, deadline_secs=0.2)
    with caplog.at_level("WARNING"):
        async with _client(app) as c:
            resp = await c.post(URL, content=_wav(), headers=_h(recognize_key, **{"X-Request-Id": "rq-1"}))
            await asyncio.sleep(0.1)  # the model goes on for at least this long after the answer
            rec.release.set()
            await _until(lambda: not service.gate.busy)
            await _until(lambda: "abandoned recognition" in caplog.text)
    assert resp.status_code == 504
    [line] = _failure_lines(caplog)
    assert line.startswith(
        f"request rq-1 failed: status=504 code=deadline_exceeded key={keys.key_prefix(recognize_key)}"
    )
    for key in ("audio_ms=", "decode=", "wait=", "inference=", "total="):
        assert key in line
    finished = [r.getMessage() for r in caplog.records if "abandoned recognition" in r.getMessage()]
    assert len(finished) == 1 and finished[0].startswith("request rq-1:")
    ms = int(finished[0].split("after ")[1].split(" ms")[0])
    answered_after = int(line.split("inference=")[1].split()[0])
    assert ms >= answered_after + 99  # what it took in all, not up to the answer (both cut to whole ms)
    assert "Find" not in caplog.text


async def test_busy_is_logged_with_wait(db_session, recognize_key, caplog):
    rec = HeldRecognizer()
    app, _ = _make(db_session, rec, max_waiting=2, wait_secs=0.1, deadline_secs=30.0)
    with caplog.at_level("WARNING"):
        async with _client(app) as c:
            first = asyncio.create_task(c.post(URL, content=_wav(), headers=_h(recognize_key)))
            await asyncio.to_thread(rec.started.wait, 10)
            await c.post(URL, content=_wav(), headers=_h(recognize_key))
            rec.release.set()
            assert (await first).status_code == 200
    [line] = _failure_lines(caplog)
    assert "status=503 code=busy" in line and "wait=" in line


# --- keep-warm decode ----------------------------------------------------------------


def _ready_service(rec=None):
    service = RecognizeService(rec or FakeRecognizer())
    service.mark_ready()
    return service


async def test_keep_warm_runs_the_request_decode_path(monkeypatch):
    from specivo_speech.realtime import audio

    calls = []
    real_decode = audio.decode

    def spy(data, *a, **k):
        out = real_decode(data, *a, **k)
        calls.append((data[:4], out.duration_ms))
        return out

    monkeypatch.setattr(audio, "decode", spy)
    rec = FakeRecognizer()
    slots = asyncio.Semaphore(2)
    assert await _ready_service(rec).keep_warm_once(slots) is True
    assert calls == [(b"RIFF", 500)]  # a real ffprobe + ffmpeg decode of 0.5 s
    assert rec.calls == 1
    assert not slots.locked() and slots._value == 2  # slot given back


async def test_keep_warm_skips_decode_when_slots_are_busy(monkeypatch):
    from specivo_speech.realtime import audio

    calls = []
    monkeypatch.setattr(audio, "decode", lambda *a, **k: calls.append(1))
    rec = FakeRecognizer()
    slots = asyncio.Semaphore(1)
    await slots.acquire()  # a request is decoding
    assert await _ready_service(rec).keep_warm_once(slots) is True
    assert calls == [] and rec.calls == 1


async def test_keep_warm_decode_failure_is_logged_and_recognition_still_runs(fake_clock, monkeypatch, caplog):
    from specivo_speech.realtime import audio

    def broken(*a, **k):
        raise audio.BadAudio("audio could not be decoded")

    monkeypatch.setattr(audio, "decode", broken)
    rec = FakeRecognizer()
    service = _ready_service(rec)
    with caplog.at_level("WARNING", logger="realtime.service"):
        assert await service.keep_warm_once(asyncio.Semaphore(2)) is True
        async with _keep_warm(service, 60):  # the loop keeps going
            await fake_clock.advance(2 * 60)
    assert rec.calls == 3
    assert caplog.text.count("keep-warm decode failed: BadAudio") == 3


async def test_keep_warm_round_writes_no_file(monkeypatch):
    opened: list[str] = []
    real_open = builtins.open

    def guarded_open(file, mode="r", *a, **k):
        if not isinstance(file, int) and any(m in mode for m in "wax+"):
            opened.append(str(file))
        return real_open(file, mode, *a, **k)

    def forbidden(*a, **k):
        opened.append("tempfile")
        raise AssertionError("temporary file created by keep-warm")

    service = _ready_service()
    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    for name in (
        "NamedTemporaryFile",
        "TemporaryFile",
        "SpooledTemporaryFile",
        "TemporaryDirectory",
        "mkstemp",
        "mkdtemp",
    ):
        monkeypatch.setattr(tempfile, name, forbidden)
    assert await service.keep_warm_once(asyncio.Semaphore(2)) is True
    assert opened == []


# --- settings --------------------------------------------------------------------


async def test_the_worker_never_reads_the_apis_settings(db_session, recognize_key, monkeypatch) -> None:
    """A value only the API or the housekeeper uses does not stop this process."""
    from specivo_speech.core import settings as core_settings

    for name, value in {"ROUTING_RULES": "[unclosed", "RETENTION_JOB_DAYS": "-1", "WEBHOOK_TIMEOUT_SECS": "0"}.items():
        monkeypatch.setenv(name, value)
    core_settings.get_settings.cache_clear()
    with pytest.raises(ConfigurationError):
        core_settings.get_settings()
    app, _ = _make(db_session)
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav(), headers=_h(recognize_key))
    assert resp.status_code == 200, resp.text


async def test_the_failed_key_throttle_is_the_workers_own(db_session) -> None:
    app, _ = _make(db_session, auth_failures_per_minute=6, auth_failure_burst=1)
    bad = _h("ssk_not_a_key_at_all_000000000000000000")
    async with _client(app) as c:
        assert [(await c.post(URL, content=_wav(), headers=bad)).status_code for _ in range(2)] == [401, 429]


def test_the_command_refuses_to_start_without_a_real_password(monkeypatch) -> None:
    from specivo_speech.realtime import __main__ as command

    monkeypatch.setattr(command.logs, "configure", lambda *a: None)
    monkeypatch.setattr(command.uvicorn, "run", lambda *a, **kw: pytest.fail("started"))
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DATABASE_URL", "postgresql://db.example.test/speech")
    monkeypatch.setenv("DATABASE_PASSWORD", "devpassword")
    with pytest.raises(ConfigurationError, match="DATABASE_PASSWORD"):
        command.main()

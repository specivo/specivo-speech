"""``recognize_seconds_per_day`` with calls in flight (``realtime.quota``), across processes."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest
from sqlalchemy import func, select, update

from specivo_speech.api.auth import authenticate
from specivo_speech.api.v1.errors import ApiError
from specivo_speech.core.ids import new_id
from specivo_speech.core.settings import RealtimeSettings, RetentionSettings
from specivo_speech.housekeeper.retention import RetentionSweeper
from specivo_speech.realtime import quota
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import clock, consumption, recognize_calls, tenants, usage
from specivo_speech.store.tables import recognize_calls as calls_table
from specivo_speech.store.tables import usage_records
from specivo_speech.store.types import utc_after
from tests import helpers
from tests.conftest import Tenant
from tests.test_realtime import URL, FakeRecognizer, _client, _h, _make, _wav, create_key

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]


@pytest.fixture
def recognize_key(north: Tenant) -> str:
    return create_key(north, "phone", ["recognize"])


# The deployment's settings: no default quota.
NO_DEFAULT = RealtimeSettings()


def _limit(tenant: Tenant, seconds: int) -> None:
    with begin() as conn:
        assert tenants.set_quota(conn, tenant.id, "recognize_seconds_per_day", seconds)


def _rows(table) -> int:
    with guard.unguarded(), begin() as conn:
        return conn.execute(select(func.count()).select_from(table)).scalar_one()


def _used(tenant: Tenant) -> int:
    with begin() as conn:
        return consumption.recognized_audio(conn, tenant.context).total


async def _until(condition, secs: float = 5.0) -> None:
    """Polls in a thread: on SQLite a synchronous read on the event loop would wait for a write
    lock that only this loop can release."""
    async with asyncio.timeout(secs):
        while not await asyncio.to_thread(condition):
            await asyncio.sleep(0.02)


class _Held(FakeRecognizer):
    """Runs until released."""

    def __init__(self) -> None:
        super().__init__()
        self.started, self.release = threading.Event(), threading.Event()

    def recognize(self, pcm, word_timestamps, language=None):
        self.started.set()
        self.release.wait(10)
        return super().recognize(pcm, word_timestamps, language)


class _Broken(FakeRecognizer):
    def recognize(self, pcm, word_timestamps, language=None):
        raise RuntimeError("the model broke")


async def test_a_call_in_flight_counts_in_another_process(db, north, recognize_key):
    _limit(north, 3)
    held = _Held()
    one, _ = _make(db, held)
    two, _ = _make(db, FakeRecognizer())
    async with _client(one) as a, _client(two) as b:
        first = asyncio.create_task(a.post(URL, content=_wav(), headers=_h(recognize_key)))  # 2 s
        await asyncio.to_thread(held.started.wait, 5)
        assert _used(north) == 2000
        refused = await b.post(URL, content=_wav(), headers=_h(recognize_key))
        assert refused.status_code == 429, refused.text
        error = refused.json()["error"]
        assert error["code"] == "quota_exceeded" and error["details"]["used"] == 2.0
        assert int(refused.headers["Retry-After"]) == 8  # the deadline: only the other call is in the way
        assert _rows(calls_table) == 1  # the refused call left none
        fits = await b.post(URL, content=_wav(1.0), headers=_h(recognize_key))
        assert fits.status_code == 200
        held.release.set()
        assert (await first).status_code == 200
    await _until(lambda: _rows(calls_table) == 0)
    assert _rows(usage_records) == 2 and _used(north) == 3000  # replaced, not added


def _call(audio_ms: int = 1000) -> quota.Call:
    return quota.Call(new_id(), audio_ms, 8, 8)


async def test_the_deployments_default_is_the_workers_own_setting(db, recognize_key):
    app, _ = _make(db, tenant_recognize_seconds_per_day=3)
    async with _client(app) as client:
        assert (await client.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 200  # 2 s
        refused = await client.post(URL, content=_wav(), headers=_h(recognize_key))
    assert refused.status_code == 429 and refused.json()["error"]["details"]["limit"] == 3


@pytest.mark.parametrize("round_", range(3))
async def test_a_burst_admits_exactly_as_many_calls_as_fit(db, north, recognize_key, round_):
    _limit(north, 5)
    principal = await authenticate(recognize_key)
    assert principal is not None
    answers = await asyncio.gather(
        *(quota.reserve(principal, _call(), NO_DEFAULT) for _ in range(12)), return_exceptions=True
    )
    refused = [a for a in answers if isinstance(a, ApiError)]
    assert answers.count(True) == 5 and len(refused) == 7, answers
    assert _used(north) == 5000
    # Nothing is recorded yet, so the rest comes back within a deadline, not at midnight.
    assert all(a.headers and int(a.headers["Retry-After"]) == 8 for a in refused)


async def test_only_recorded_audio_blocks_until_midnight(db, north, recognize_key):
    _limit(north, 5)
    principal = await authenticate(recognize_key)
    assert principal is not None
    with begin(north.context) as conn:
        usage.add(conn, north.context, usage.Usage(kind="recognize", audio_ms=3000))
    assert await quota.reserve(principal, _call(1000), NO_DEFAULT)
    with pytest.raises(ApiError) as waits:  # 3 recorded, 1 in flight: it fits when that one is gone
        await quota.reserve(principal, _call(2000), NO_DEFAULT)
    assert waits.value.status == 429 and waits.value.headers == {"Retry-After": "8"}
    assert "in progress" in waits.value.message
    with pytest.raises(ApiError) as full:
        await quota.reserve(principal, _call(3000), NO_DEFAULT)
    assert full.value.headers is not None and "UTC day" in full.value.message
    with begin() as conn:
        left = (clock.next_period(conn, "day") - clock.now(conn)).total_seconds()
    assert int(full.value.headers["Retry-After"]) == pytest.approx(left, abs=5)


async def test_a_reservation_waits_for_the_others_for_a_bounded_time(db, north, recognize_key):
    """Another process of the tenant stuck in its reservation: 503 ``busy`` in time."""
    _limit(north, 5)
    principal = await authenticate(recognize_key)
    assert principal is not None
    if db.dialect.name != "postgresql":
        pytest.skip("SQLite has one writer at a time")
    with begin(north.context) as conn:
        recognize_calls.lock(conn, north.context, 1)
        started = time.monotonic()
        with pytest.raises(ApiError) as busy:
            await quota.reserve(principal, quota.Call(new_id(), 1000, 8, 0.6), NO_DEFAULT)
        assert time.monotonic() - started < 1.5  # half of what the call had left, and the answer
    assert (busy.value.status, busy.value.code) == (503, "busy")
    assert await quota.reserve(principal, _call(), NO_DEFAULT)


async def test_a_cancelled_call_gives_its_audio_back(db, north, recognize_key, monkeypatch):
    """Cancelled after its row was written and before the model ran (a client that left)."""
    _limit(north, 60)
    app, _ = _make(db, FakeRecognizer())
    reserved, reserve = asyncio.Event(), quota.reserve

    async def slow(*args):
        counted = await reserve(*args)
        reserved.set()
        await asyncio.sleep(30)
        return counted

    monkeypatch.setattr(quota, "reserve", slow)
    async with _client(app) as c:
        call = asyncio.create_task(c.post(URL, content=_wav(), headers=_h(recognize_key)))
        await asyncio.wait_for(reserved.wait(), 5)
        assert await asyncio.to_thread(_used, north) == 2000
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await _until(lambda: _rows(calls_table) == 0)


@pytest.mark.parametrize("how", ["busy", "error", "deadline"])
async def test_a_call_without_a_record_gives_its_audio_back(db, north, recognize_key, how):
    _limit(north, 60)
    held = _Held()
    recognizer = {"busy": held, "error": _Broken(), "deadline": held}[how]
    cfg = {"max_waiting": 0} if how == "busy" else {"deadline_secs": 0.4} if how == "deadline" else {}
    app, _ = _make(db, recognizer, **cfg)
    async with _client(app) as c:
        if how == "error":
            with pytest.raises(RuntimeError, match="the model broke"):
                await c.post(URL, content=_wav(), headers=_h(recognize_key))
            await _until(lambda: _rows(calls_table) == 0)
            return
        first = asyncio.create_task(c.post(URL, content=_wav(), headers=_h(recognize_key)))
        await asyncio.to_thread(held.started.wait, 5)
        if how == "busy":
            assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 503
            await _until(lambda: _rows(calls_table) == 1)  # the first one's
        else:
            assert (await first).status_code == 504
            assert _rows(calls_table) == 1 and _used(north) == 2000  # the model still runs
        held.release.set()
        await first
        await _until(lambda: _rows(calls_table) == 0 and _rows(usage_records) == 1)
    assert _used(north) == 2000


async def test_a_killed_process_leaves_nothing_for_good(db, north, recognize_key, test_settings):
    """The row of a call whose process died stops counting at its expiry, and the
    housekeeper's sweep removes it."""
    _limit(north, 3)
    principal = await authenticate(recognize_key)
    assert principal is not None
    await quota.reserve(principal, _call(3000), NO_DEFAULT)
    with guard.unguarded(), begin() as conn:
        left = conn.execute(select(calls_table.c.expires_at)).scalar_one()
    app, _ = _make(db, FakeRecognizer())
    async with _client(app) as c:
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 429
        with guard.unguarded(), begin() as conn:
            conn.execute(update(calls_table).values(expires_at=utc_after(-1)))
        assert _used(north) == 0
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 200
        await _until(lambda: _rows(usage_records) == 1)
    assert _rows(calls_table) == 1
    with begin() as conn:
        recognize_calls.reserve(conn, north.context, new_id(), 1000, 60)
    report = RetentionSweeper(helpers.store_of(test_settings), RetentionSettings().retention_limits()).run_once()
    assert report.recognize_calls == 1 and not report.failed_steps
    assert _rows(calls_table) == 1  # the live one
    assert 50 < (left - helpers.db_now()).total_seconds() <= 8 + quota.GRACE_SECS


async def test_a_call_longer_than_the_quota_is_413(db, north, recognize_key):
    _limit(north, 1)
    app, _ = _make(db, FakeRecognizer())
    async with _client(app) as c:
        resp = await c.post(URL, content=_wav(), headers=_h(recognize_key))
    assert resp.status_code == 413
    assert resp.json()["error"]["details"]["quota"] == "recognize_seconds_per_day"
    assert _rows(calls_table) == 0


async def test_without_a_quota_nothing_is_written(db, north, recognize_key, monkeypatch):
    monkeypatch.setattr(recognize_calls, "reserve", lambda *_a: pytest.fail("reserved without a quota"))
    app, _ = _make(db, FakeRecognizer())
    async with _client(app) as c:
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 200

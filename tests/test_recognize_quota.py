"""``recognize_seconds_per_day`` with calls in flight (``realtime.quota``), across processes."""

from __future__ import annotations

import asyncio
import threading

import pytest
from sqlalchemy import func, select, update

from specivo_speech.api.auth import authenticate
from specivo_speech.api.v1.errors import ApiError
from specivo_speech.realtime import quota
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import consumption, recognize_calls, tenants
from specivo_speech.store.tables import recognize_calls as calls_table
from specivo_speech.store.tables import usage_records
from specivo_speech.store.types import utc_after
from tests.conftest import Tenant
from tests.test_realtime import URL, FakeRecognizer, _client, _h, _make, _wav, create_key

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]


@pytest.fixture
def recognize_key(north: Tenant) -> str:
    return create_key(north, "phone", ["recognize"])


def _limit(tenant: Tenant, seconds: int) -> None:
    with begin() as conn:
        assert tenants.set_quota(conn, tenant.id, "recognize_seconds_per_day", seconds)


def _rows(table) -> int:
    with guard.unguarded(), begin() as conn:
        return conn.execute(select(func.count()).select_from(table)).scalar_one()


def _used(tenant: Tenant) -> int:
    with begin() as conn:
        return consumption.recognized_audio_ms(conn, tenant.context)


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
        assert 1 <= int(refused.headers["Retry-After"]) <= 86400
        assert _rows(calls_table) == 1  # the refused call left none
        fits = await b.post(URL, content=_wav(1.0), headers=_h(recognize_key))
        assert fits.status_code == 200
        held.release.set()
        assert (await first).status_code == 200
    await _until(lambda: _rows(calls_table) == 0)
    assert _rows(usage_records) == 2 and _used(north) == 3000  # replaced, not added


async def test_calls_at_the_same_moment_never_pass_the_quota(db, north, recognize_key):
    _limit(north, 5)
    principal = await authenticate(recognize_key)
    assert principal is not None
    answers = await asyncio.gather(*(quota.reserve(principal, 1000, 8) for _ in range(12)), return_exceptions=True)
    refused = [a for a in answers if isinstance(a, ApiError)]
    assert len(refused) + sum(a is not None and not isinstance(a, BaseException) for a in answers) == 12
    assert len(refused) >= 7 and _used(north) <= 5000
    for _ in range(5):  # what simultaneous refusals left is there for the next calls
        if _used(north) < 5000:
            await quota.reserve(principal, 1000, 8)
    with pytest.raises(ApiError):
        await quota.reserve(principal, 1000, 8)
    assert _used(north) == 5000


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


async def test_a_killed_process_leaves_nothing_for_good(db, north, recognize_key):
    """The row of a call whose process died stops counting at its expiry, and the tenant's
    next call removes it."""
    _limit(north, 3)
    principal = await authenticate(recognize_key)
    assert principal is not None
    await quota.reserve(principal, 3000, 8)
    with guard.unguarded(), begin() as conn:
        left = conn.execute(select(calls_table.c.expires_at)).scalar_one()
    app, _ = _make(db, FakeRecognizer())
    async with _client(app) as c:
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 429
        with guard.unguarded(), begin() as conn:
            conn.execute(update(calls_table).values(expires_at=utc_after(-1)))
        assert _used(north) == 0
        assert (await c.post(URL, content=_wav(), headers=_h(recognize_key))).status_code == 200
        await _until(lambda: _rows(calls_table) == 0)
    from tests.helpers import db_now

    assert 50 < (left - db_now()).total_seconds() <= 8 + quota.GRACE_SECS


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

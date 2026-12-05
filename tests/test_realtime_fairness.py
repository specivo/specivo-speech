"""The realtime gate shared between tenants, the shared gate of the pinned models, the
worker's status route, and the database pool settings.

The gate tests need no database; the HTTP tests use real keys (PostgreSQL) and a fake
recogniser.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import numpy as np
import pytest

from specivo_speech.api.v1.schemas.recognize import RecognizeStatus
from specivo_speech.core import keys
from specivo_speech.core.settings import ConfigurationError, RealtimeSettings, Settings
from specivo_speech.realtime.gate import Busy, Gate
from specivo_speech.realtime.pinned import PinnedModels
from specivo_speech.realtime.service import RecognizeService, model_entry
from specivo_speech.store import engine as store_engine
from tests.conftest import Tenant, operator_headers
from tests.test_realtime import URL, FakeRecognizer, _assert_error, _client, _h, _make, _wav, create_key

STATUS_URL = "/v1/recognize/status"


def _later(secs: float = 5.0) -> float:
    return asyncio.get_running_loop().time() + secs


async def _until(predicate, secs: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + secs
    while not predicate():
        assert loop.time() < deadline, "timed out"
        await asyncio.sleep(0.01)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


class Holder:
    """Requests of tenants on a gate: each one takes the gate, records its turn and holds
    the gate until the test releases it."""

    def __init__(self, gate: Gate) -> None:
        self.gate = gate
        self.order: list[str] = []
        self.tasks: dict[str, asyncio.Task[None]] = {}

    def ask(self, name: str, tenant: str) -> asyncio.Task[None]:
        async def run() -> None:
            await self.gate.acquire(_later(), tenant)
            self.order.append(name)

        task = asyncio.ensure_future(run())
        self.tasks[name] = task
        return task


# --- fairness of the gate ---------------------------------------------------------------


async def test_one_tenant_alone_may_fill_the_whole_waiting_room():
    gate = Gate(max_waiting=3, wait_secs=5)
    requests = Holder(gate)
    requests.ask("a0", "a")
    for i in range(1, 4):
        requests.ask(f"a{i}", "a")
    await _settle()
    assert gate.busy and gate.waiting == 3
    with pytest.raises(Busy):  # the room is full and nobody else is in it
        await gate.acquire(_later(), "a")
    for _ in range(4):
        gate.release()
        await _settle()
    assert requests.order == ["a0", "a1", "a2", "a3"]  # one tenant: in order of arrival
    assert not gate.busy and gate.waiting == 0


async def test_another_tenant_takes_the_place_of_the_newest_waiter_of_a_full_room():
    gate = Gate(max_waiting=2, wait_secs=5)
    requests = Holder(gate)
    for name in ("a0", "a1", "a2"):
        requests.ask(name, "a")
    await _settle()
    assert gate.waiting == 2
    requests.ask("b1", "b")
    await _settle()
    with pytest.raises(Busy):
        await requests.tasks["a2"]  # displaced: the newest of the tenant with the largest share
    assert gate.waiting == 2
    gate.release()
    await _settle()
    gate.release()
    await _settle()
    gate.release()
    await _settle()
    assert requests.order == ["a0", "b1", "a1"]  # b was never served: its turn comes first


async def test_the_running_request_counts_in_a_share_and_equal_shares_are_not_displaced():
    gate = Gate(max_waiting=2, wait_secs=5)
    requests = Holder(gate)
    requests.ask("a0", "a")
    requests.ask("a1", "a")
    requests.ask("b1", "b")
    await _settle()
    requests.ask("c1", "c")  # a holds the gate and a place: two more than c
    await _settle()
    with pytest.raises(Busy):
        await requests.tasks["a1"]
    with pytest.raises(Busy):
        await gate.acquire(_later(), "d")  # a, b and c hold one each: not two more than d
    with pytest.raises(Busy):
        await gate.acquire(_later(), "a")  # nor than a
    assert gate.waiting == 2
    for _ in range(3):
        gate.release()
        await _settle()
    assert requests.order == ["a0", "b1", "c1"]


async def test_hand_off_goes_round_robin_between_tenants():
    gate = Gate(max_waiting=6, wait_secs=5)
    requests = Holder(gate)
    requests.ask("a0", "a")
    for name, tenant in (("a1", "a"), ("a2", "a"), ("b1", "b"), ("b2", "b"), ("c1", "c")):
        requests.ask(name, tenant)
    await _settle()
    for _ in range(6):
        gate.release()
        await _settle()
    assert requests.order == ["a0", "b1", "c1", "a1", "b2", "a2"]


async def test_a_wait_that_runs_out_leaves_the_room():
    gate = Gate(max_waiting=2, wait_secs=0.05)
    assert await gate.try_acquire()
    with pytest.raises(Busy):
        await gate.acquire(_later(), "a")
    assert gate.waiting == 0 and gate.busy
    gate.release()
    assert not gate.busy


async def test_a_wait_never_runs_past_the_deadline():
    gate = Gate(max_waiting=2, wait_secs=10)
    assert await gate.try_acquire()
    loop = asyncio.get_running_loop()
    start = loop.time()
    with pytest.raises(Busy):
        await gate.acquire(start + 0.05, "a")
    assert loop.time() - start < 1
    gate.release()


async def test_a_cancelled_waiter_leaves_the_room_and_a_cancelled_hand_off_passes_on():
    gate = Gate(max_waiting=3, wait_secs=5)
    requests = Holder(gate)
    requests.ask("a0", "a")
    requests.ask("b1", "b")
    requests.ask("c1", "c")
    await _settle()
    requests.tasks["b1"].cancel()
    await _settle()
    assert gate.waiting == 1
    # handed over and cancelled before it ran: the gate passes on to the next waiter
    gate.release()
    requests.tasks["c1"].cancel()
    await _settle()
    assert requests.order == ["a0"]
    assert not gate.busy and gate.waiting == 0


async def test_keep_warm_never_takes_the_gate_from_a_waiter():
    gate = Gate(max_waiting=2, wait_secs=5)
    requests = Holder(gate)
    requests.ask("a0", "a")
    requests.ask("b1", "b")
    await _settle()
    gate.release()  # handed straight to b1: the gate never looks free
    assert gate.busy
    assert not await gate.try_acquire()
    await _settle()
    gate.release()
    assert await gate.try_acquire()
    gate.release()


async def test_a_waiting_tenant_is_not_starved_by_tenants_that_come_and_go():
    """Tenants a and d send one request at a time (their turn is forgotten while they have
    none waiting); c keeps a backlog. c still gets every third turn: three tenants in turn."""
    gate = Gate(max_waiting=8, wait_secs=30)
    requests = Holder(gate)
    requests.ask("x0", "x")
    for i in range(1, 5):
        requests.ask(f"c{i}", "c")
    await _settle()
    for i in range(8):
        tenant = "a" if i % 2 == 0 else "d"
        requests.ask(f"{tenant}{i}", tenant)
        await _settle()
        gate.release()
        await _settle()
    served = requests.order[1:]
    c_turns = [i for i, name in enumerate(served) if name.startswith("c")]
    assert len(c_turns) == 3, served
    assert all(later - earlier <= 3 for earlier, later in zip([-1, *c_turns], c_turns, strict=False)), served
    while gate.busy:
        gate.release()
        await _settle()


async def test_a_cancelled_hand_off_keeps_the_tenants_turn():
    gate = Gate(max_waiting=3, wait_secs=5)
    requests = Holder(gate)
    requests.ask("a0", "a")
    requests.ask("b1", "b")
    requests.ask("a1", "a")
    await _settle()
    gate.release()  # handed to b1 (never served)...
    requests.tasks["b1"].cancel()  # ...which is cancelled before it runs: a1 gets the gate
    await _settle()
    requests.ask("b2", "b")
    requests.ask("a2", "a")
    await _settle()
    gate.release()
    await _settle()
    assert requests.order == ["a0", "a1", "b2"]  # b did not lose its turn to the cancelled request
    gate.release()
    await _settle()
    gate.release()


# --- the shared gate of the pinned models -------------------------------------------------


def _two_models(shared_gate: bool, delay: float = 0.0, max_waiting: int = 2) -> PinnedModels:
    first, second = FakeRecognizer(delay), FakeRecognizer(delay)
    second.model_id = "whisper-base"
    services = [RecognizeService(first, max_waiting), RecognizeService(second, max_waiting)]
    for service in services:
        service.mark_ready()
    entries = [model_entry("gigaam-v4-ctc"), model_entry("whisper-base")]
    return PinnedModels(services, entries, shared_gate=shared_gate)


def test_the_shared_gate_is_off_by_default_and_one_gate_when_on():
    assert RealtimeSettings().shared_gate is False
    assert RealtimeSettings(REALTIME_SHARED_GATE="true").shared_gate is True
    with pytest.raises(ConfigurationError):
        RealtimeSettings(REALTIME_SHARED_GATE="sometimes")
    apart, shared = _two_models(False), _two_models(True)
    assert apart.services["gigaam-v4-ctc"].gate is not apart.services["whisper-base"].gate
    assert shared.services["gigaam-v4-ctc"].gate is shared.services["whisper-base"].gate


async def test_with_a_shared_gate_one_recognition_runs_at_a_time_on_the_worker():
    models = _two_models(True, delay=0.3)
    gigaam, whisper = models.services["gigaam-v4-ctc"], models.services["whisper-base"]
    pcm = np.zeros(16000, np.float32)
    first = asyncio.ensure_future(gigaam.recognize(pcm, False, _later(), tenant="a"))
    await _settle()
    second = asyncio.ensure_future(whisper.recognize(pcm, False, _later(), tenant="b"))
    await _settle()
    assert gigaam.busy and not whisper.busy
    assert (gigaam.waiting, whisper.waiting, models.waiting) == (0, 1, 1)
    assert await whisper.keep_warm_once() is False  # the shared gate is taken
    await first
    _, wait_ms, _ = await second
    assert wait_ms >= 200  # the second model waited for the first
    assert not gigaam.busy and not whisper.busy and models.waiting == 0


async def test_without_a_shared_gate_two_models_recognise_at_once():
    models = _two_models(False, delay=0.3)
    gigaam, whisper = models.services["gigaam-v4-ctc"], models.services["whisper-base"]
    pcm = np.zeros(16000, np.float32)
    results = await asyncio.gather(
        gigaam.recognize(pcm, False, _later(), tenant="a"), whisper.recognize(pcm, False, _later(), tenant="b")
    )
    assert all(wait_ms < 200 for _, wait_ms, _ in results)


async def test_the_shared_waiting_room_is_one_room_for_every_model():
    models = _two_models(True, delay=0.3, max_waiting=1)
    gigaam, whisper = models.services["gigaam-v4-ctc"], models.services["whisper-base"]
    pcm = np.zeros(16000, np.float32)
    running = asyncio.ensure_future(gigaam.recognize(pcm, False, _later(), tenant="a"))
    await _settle()
    waiting = asyncio.ensure_future(whisper.recognize(pcm, False, _later(), tenant="b"))
    await _settle()
    with pytest.raises(Busy):  # the one place is taken (by a request for the other model)
        await gigaam.recognize(pcm, False, _later(), tenant="b")
    await asyncio.gather(running, waiting)


# --- fairness over HTTP -------------------------------------------------------------------


class BlockingRecognizer(FakeRecognizer):
    """Recognises only once the test lets it: no timing in the test."""

    def __init__(self) -> None:
        super().__init__()
        self.go = threading.Event()

    def recognize(self, pcm, word_timestamps, language=None):
        assert self.go.wait(10), "the test never let the model run"
        return super().recognize(pcm, word_timestamps, language)


async def test_another_tenant_gets_in_while_one_tenant_keeps_the_model_busy(db, north: Tenant, south: Tenant):
    hog = create_key(north, "phone", ["recognize"])
    other = create_key(south, "phone", ["recognize"])
    recognizer = BlockingRecognizer()
    app, service = _make(db, recognizer, max_waiting=2, wait_secs=8.0)
    async with _client(app) as c:
        flood = []
        for waiting in range(3):  # one at a time: decodes are capped at two at once
            flood.append(asyncio.ensure_future(c.post(URL, content=_wav(), headers=_h(hog))))
            await _until(lambda n=waiting: service.busy and service.waiting == n)
        polite = asyncio.ensure_future(c.post(URL, content=_wav(), headers=_h(other)))
        await _until(lambda: any(f.done() for f in flood))  # the hog's newest request was displaced
        assert service.waiting == 2 and not polite.done()
        recognizer.go.set()
        answers = await asyncio.gather(*flood)
        polite_answer = await polite
    assert polite_answer.status_code == 200
    codes = [r.status_code for r in answers]
    assert codes == [200, 200, 503]  # the newest of the hog's requests lost its place
    _assert_error(answers[2], 503, "busy")
    assert answers[2].headers["Retry-After"] == "1"


# --- GET /v1/recognize/status ---------------------------------------------------------------


@pytest.fixture
def operator_key(north: Tenant) -> str:
    return create_key(north, "status", [keys.OPERATOR])


async def test_status_shows_the_models_gates_and_slots_to_the_operator(db, south: Tenant, operator_key):
    app, service = _make(db, FakeRecognizer(delay=0.3), max_waiting=2)
    recognize_key = create_key(south, "phone", ["recognize"])
    async with _client(app) as c:
        running = asyncio.ensure_future(c.post(URL, content=_wav(), headers=_h(recognize_key)))
        await _until(lambda: service.busy)
        resp = await c.get(STATUS_URL, headers={"Authorization": f"Bearer {operator_key}"})
        assert (await running).status_code == 200
    assert resp.status_code == 200, resp.text
    assert resp.headers["Cache-Control"] == "no-store"
    body = resp.json()
    RecognizeStatus.model_validate(body)
    assert body["ready"] is True and body["shared_gate"] is False and body["max_waiting"] == 2
    [model] = body["models"]
    assert model["id"] == "gigaam-v4-ctc"
    assert model["ready"] is True and model["busy"] is True and model["waiting"] == 0
    assert model["load_error"] is None and model["idle_secs"] >= 0
    assert body["decode_slots"] == {"in_use": 0, "limit": 2}
    assert body["body_slots"] == {"in_use": 0, "limit": 16}


async def test_status_while_loading_shows_the_load_error(db, operator_key):
    app, service = _make(db, ready=False)
    service.load_error = "RuntimeError: weights missing"
    async with _client(app) as c:
        body = (await c.get(STATUS_URL, headers={"Authorization": f"Bearer {operator_key}"})).json()
    assert body["ready"] is False
    assert body["models"][0]["ready"] is False
    assert body["models"][0]["load_error"] == "RuntimeError: weights missing"


async def test_status_needs_the_operator_scope(db, north: Tenant):
    admin = create_key(north, "admin", ["admin"])
    recognize = create_key(north, "phone", ["recognize"])
    app, _ = _make(db)
    async with _client(app) as c:
        _assert_error(await c.get(STATUS_URL), 401, "unauthorized")
        for key in (admin, recognize):
            resp = await c.get(STATUS_URL, headers={"Authorization": f"Bearer {key}"})
            _assert_error(resp, 403, "insufficient_scope")


async def test_the_api_process_does_not_serve_the_status(client):
    resp = await client.get(STATUS_URL, headers=operator_headers())
    assert resp.status_code == 404


# --- database pool settings --------------------------------------------------------------------


def test_pool_settings_have_the_former_defaults():
    api = Settings()
    assert api.api_pool_options() == {"pool_size": 10, "max_overflow": 20, "pool_timeout": 10.0}
    assert RealtimeSettings().realtime_pool_options() == {"pool_size": 2, "max_overflow": 4, "pool_timeout": 3.0}


@pytest.mark.parametrize(
    ("cls", "values"),
    [
        (Settings, {"API_DB_POOL_SIZE": "0"}),
        (Settings, {"API_DB_POOL_MAX_OVERFLOW": "-1"}),
        (Settings, {"API_DB_POOL_TIMEOUT_SECS": "0"}),
        (Settings, {"API_DB_POOL_SIZE": "many"}),
        (RealtimeSettings, {"REALTIME_DB_POOL_SIZE": "201"}),
        (RealtimeSettings, {"REALTIME_DB_POOL_TIMEOUT_SECS": "8"}),  # not shorter than the deadline
        (RealtimeSettings, {"REALTIME_DB_POOL_TIMEOUT_SECS": "5", "RECOGNIZE_DEADLINE_SECONDS": "4"}),
    ],
)
def test_pool_settings_are_checked_at_start(cls, values):
    with pytest.raises(ConfigurationError):
        cls(**values)


def test_pool_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("REALTIME_DB_POOL_SIZE", "3")
    monkeypatch.setenv("REALTIME_DB_POOL_MAX_OVERFLOW", "0")
    monkeypatch.setenv("REALTIME_DB_POOL_TIMEOUT_SECS", "1.5")
    assert RealtimeSettings().realtime_pool_options() == {"pool_size": 3, "max_overflow": 0, "pool_timeout": 1.5}


async def test_the_api_engine_is_made_with_the_api_pool_settings(monkeypatch: pytest.MonkeyPatch):
    settings = Settings(API_DB_POOL_SIZE="4", API_DB_POOL_MAX_OVERFLOW="6", API_DB_POOL_TIMEOUT_SECS="2.5")
    monkeypatch.setattr("specivo_speech.core.settings.get_settings", lambda: settings)
    monkeypatch.setattr(store_engine, "_async", None)
    engine = store_engine.async_engine()
    try:
        pool: Any = engine.sync_engine.pool
        assert (pool.size(), pool._max_overflow, pool._timeout) == (4, 6, 2.5)
    finally:
        await engine.dispose()

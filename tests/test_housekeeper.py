"""The housekeeper process: its loops, webhook delivery (only here), a graceful stop."""

from __future__ import annotations

import signal
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from specivo_speech.core import keys
from specivo_speech.core.settings import HousekeeperSettings
from specivo_speech.housekeeper import main as housekeeper
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import keys as key_repo
from specivo_speech.store.tables import workers
from tests import helpers, v1
from tests.conftest import TEST_SECRET_KEY, database_env
from tests.webhook_receiver import Receiver, running_receiver
from tests.webhooks_kit import local_settings, register

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path)


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    with running_receiver() as r:
        yield r


def _settings(tmp_path: Any, **changes: Any) -> HousekeeperSettings:
    values: dict[str, Any] = {
        "ENVIRONMENT": "development",
        **database_env(),
        "BLOB_LOCAL_DIR": str(tmp_path / "blobs"),
        "SPEECH_SECRET_KEY": TEST_SECRET_KEY,
        "EGRESS_ALLOW_CIDRS": "127.0.0.0/8",
        "WEBHOOK_ALLOW_HTTP_LOOPBACK": True,
        "WEBHOOK_POLL_SECS": 0.05,
        "MIGRATE_ON_START": False,
        "HOUSEKEEPER_SWEEP_SECS": 3600,
        "BLOB_SWEEP_SECS": 3600,
    }
    values.update(changes)
    return HousekeeperSettings(**values)


class Running:
    """``housekeeper.run`` in a thread, stopped by its event."""

    def __init__(self, settings: HousekeeperSettings) -> None:
        self.stop = threading.Event()
        self.error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, args=(settings,), daemon=True)

    def _run(self, settings: HousekeeperSettings) -> None:
        try:
            housekeeper.run(settings, self.stop)
        except BaseException as exc:
            self.error = exc

    def __enter__(self) -> Running:
        self.thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop.set()
        self.thread.join(30)
        assert not self.thread.is_alive(), "the housekeeper did not stop"
        assert self.error is None, self.error


@pytest.fixture(autouse=True)
def _keep_the_test_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    """``run`` disposes the process's engine on its way out; the tests' engine stays."""
    from specivo_speech.store import engine

    monkeypatch.setattr(engine, "dispose_sync", lambda: None)
    monkeypatch.setattr(housekeeper, "HEARTBEAT_SECS", 0.05)


def _housekeepers() -> list[Any]:
    with guard.unguarded(), begin() as conn:
        return list(conn.execute(select(workers).where(workers.c.kind == "housekeeper")).mappings())


async def test_a_jobs_event_reaches_a_receiver_through_the_housekeeper(
    client, unauth_client, north, receiver, test_settings, tmp_path
):
    endpoint = await register(client, receiver.url)
    job = await v1.create_job(client)
    helpers.succeed(helpers.claim(), helpers.store_of(test_settings))
    with Running(_settings(tmp_path)):
        deadline = time.monotonic() + 15
        while not receiver.received and time.monotonic() < deadline:
            time.sleep(0.05)
        (row,) = _housekeepers()
        assert row["state"] == "idle" and row["pool"] is None
        with begin() as conn:
            _, operator = key_repo.create(conn, north.context, name="status-reader", scopes=[keys.OPERATOR])
        status = await unauth_client.get("/v1/admin/status", headers={"Authorization": f"Bearer {operator}"})
        listed = [w for w in status.json()["workers"] if w["kind"] == "housekeeper"]
        assert [(w["id"], w["pools"]) for w in listed] == [(str(row["id"]), [])]
    assert len(receiver.received) == 1, "no delivery"
    assert job["id"] in receiver.received[0].body.decode()
    assert endpoint["id"]
    (row,) = _housekeepers()
    assert row["state"] == "stopped"


async def test_delivery_off_sends_nothing(client, receiver, test_settings, tmp_path):
    await register(client, receiver.url)
    await v1.create_job(client)
    helpers.succeed(helpers.claim(), helpers.store_of(test_settings))
    with Running(_settings(tmp_path, WEBHOOK_DELIVERY_ENABLED=False)):
        time.sleep(0.5)
    assert receiver.received == []


def test_the_daemons_deliver_nothing_and_sweep_nothing() -> None:
    """Webhook delivery, the blob sweep and the expiry of idempotency keys moved out of
    the daemons: they run only the lease recovery."""
    from specivo_speech.queue import recovery
    from specivo_speech.workers import daemon_main

    for gone in ("_webhooks", "_blob_sweep"):
        assert not hasattr(daemon_main, gone)
    assert not hasattr(recovery, "purge_idempotency_keys")
    source = open(daemon_main.__file__).read()  # noqa: PTH123, SIM115
    assert "webhooks" not in source.split('"""', 2)[2]


def test_a_signal_while_waiting_for_the_database_stops_the_start(
    db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from sqlalchemy.exc import OperationalError

    from specivo_speech.store import migrate

    stop = threading.Event()

    def not_ready(migrate_on_start: bool) -> None:
        stop.set()  # SIGTERM arrives while PostgreSQL is not ready
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(migrate, "prepare_schema", not_ready)
    started = time.monotonic()
    housekeeper.run(_settings(tmp_path), stop)
    assert time.monotonic() - started < 3
    assert _housekeepers() == []


def test_sigterm_sets_the_stop_flag() -> None:
    housekeeper.shutdown_flag.clear()
    try:
        with housekeeper._shutdown_on_signals():
            signal.raise_signal(signal.SIGTERM)
            assert housekeeper.shutdown_flag.is_set()
    finally:
        housekeeper.shutdown_flag.clear()


def test_the_retention_sweep_holds_its_own_lease(db: Any, tmp_path: Any) -> None:
    from specivo_speech.blob.local import LocalBlobStore
    from specivo_speech.store.leases import BLOB_SWEEP, MARGIN_SECS, RETENTION_SWEEP

    settings = _settings(tmp_path, HOUSEKEEPER_SWEEP_SECS=300, HOUSEKEEPER_SWEEP_MAX_SECS=90)
    loop = housekeeper._retention_sweep(settings, LocalBlobStore(tmp_path), holder="housekeeper-two")
    assert (loop.every_secs, loop.first_after_secs, loop.name) == (300, 60, "retention-sweep")
    assert loop.lease.name == RETENTION_SWEEP != BLOB_SWEEP
    assert (loop.lease.ttl_secs, loop.lease.holder) == (90 + MARGIN_SECS, "housekeeper-two")
    first = housekeeper._retention_sweep(_settings(tmp_path), LocalBlobStore(tmp_path), holder="housekeeper-one")
    assert first.lease.try_take()
    try:
        assert loop.run_now() is None and loop.skipped == 1  # a second housekeeper skips the interval
    finally:
        first.lease.release()
    blob = housekeeper._blob_sweep(_settings(tmp_path, BLOB_SWEEP_MAX_SECS=30), LocalBlobStore(tmp_path), "h")
    assert (blob.lease.name, blob.lease.ttl_secs, blob.lease.holder) == (BLOB_SWEEP, 30 + MARGIN_SECS, "h")


def test_a_failing_sweep_marks_the_housekeeper_in_error(tmp_path: Any) -> None:
    """The heartbeat alone would hide a housekeeper that deletes nothing: after each run
    the worker row says ``error`` while a step fails, ``idle`` again once all succeed."""
    from specivo_speech.blob.local import LocalBlobStore

    results: list[bool] = []
    loop = housekeeper._retention_sweep(_settings(tmp_path), LocalBlobStore(tmp_path), results.append)
    sweeper = loop.sweeper
    sweeper.steps = lambda: [("files", _fails)]
    sweeper.run_once()
    sweeper.steps = lambda: []
    sweeper.run_once()
    assert results == [False, True]
    assert housekeeper._HEALTH == {True: "idle", False: "error"}


def _fails(report: Any, budget: Any) -> None:
    raise RuntimeError("the store is unreachable")

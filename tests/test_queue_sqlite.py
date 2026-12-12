"""The queue on SQLite: claims of many threads, wake-ups inside the process, what an earlier
process left running, and the doctor's checks of the file.

Needs no database server and runs whatever ``SPEECH_TEST_DB`` is.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, text

from specivo_speech.cli import doctor
from specivo_speech.core.ids import new_id
from specivo_speech.doctor import Status
from specivo_speech.queue import recovery
from specivo_speech.queue.config import QueueConfig
from specivo_speech.queue.wakeup import LocalWaiter, PollingWaiter, make_waiter
from specivo_speech.store import guard
from specivo_speech.store.engine import abegin, begin
from specivo_speech.store.repos import claiming, jobs, workers
from tests import helpers
from tests.conftest import Tenant, make_tenant
from tests.databases import sqlite_store


@pytest.fixture
def eng(tmp_path: Path) -> Iterator[Engine]:
    with sqlite_store(tmp_path) as engine:
        yield engine


@pytest.fixture
def tenant(eng: Engine) -> Tenant:
    return make_tenant("local")


def _new(pool: str = "inference") -> jobs.NewJob:
    return jobs.NewJob(id=new_id(), request={}, pool=pool)


def _job(tenant: Tenant, pool: str = "inference") -> uuid.UUID:
    with begin() as conn:
        return jobs.create(conn, tenant.context, _new(pool)).id


# -- claims ---------------------------------------------------------------------------------


def test_threads_claim_distinct_jobs_without_a_lock_error(tenant: Tenant) -> None:
    queued = {_job(tenant) for _ in range(40)}
    claimed: list[uuid.UUID] = []
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def work() -> None:
        who = claiming.Claimant(new_id(), 300)
        try:
            start.wait(10)
            while True:
                with begin() as conn:
                    job = claiming.claim_next(conn, ("inference",), who)
                if job is None:
                    return
                claimed.append(job.id)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert errors == []
    assert len(claimed) == 40 and set(claimed) == queued


# -- wake-ups -------------------------------------------------------------------------------


def _wakes(waiter: LocalWaiter, timeout: float = 0.05) -> bool:
    return waiter.wait(timeout, threading.Event())


def test_a_committed_job_wakes_its_pool_only(tenant: Tenant) -> None:
    inference, media = LocalWaiter(("inference",)), LocalWaiter(("media",))
    _job(tenant, "media")
    _job(tenant, "media")
    assert _wakes(media) and not _wakes(media)  # one claim answers both
    assert not _wakes(inference)


def test_a_rolled_back_job_wakes_nobody(tenant: Tenant) -> None:
    waiter = LocalWaiter(("inference",))
    with pytest.raises(RuntimeError), begin() as conn:
        jobs.create(conn, tenant.context, _new())
        raise RuntimeError("roll back")
    with begin() as conn:  # the same pooled connection: nothing is left over on it
        conn.execute(text("SELECT 1"))
    assert not _wakes(waiter)


async def test_a_job_the_api_queues_wakes_its_pool(tenant: Tenant) -> None:
    waiter = LocalWaiter(("inference",))
    async with abegin() as conn:
        await conn.run_sync(jobs.create, tenant.context, _new())
    assert _wakes(waiter)


def test_a_waiting_worker_wakes_at_once_and_finds_the_job(tenant: Tenant) -> None:
    waiter = LocalWaiter(("inference",))
    found: list[tuple[float, uuid.UUID]] = []
    started = threading.Event()

    def wait() -> None:
        begun = time.monotonic()
        started.set()
        if _wakes(waiter, 30):
            found.append((time.monotonic() - begun, helpers.claim().id))

    thread = threading.Thread(target=wait)
    thread.start()
    started.wait(5)
    time.sleep(0.2)
    job_id = _job(tenant)
    thread.join(20)
    assert [job for _, job in found] == [job_id] and found[0][0] < 5


def test_a_shutdown_ends_the_wait(eng: Engine) -> None:
    shutdown = threading.Event()
    shutdown.set()
    begun = time.monotonic()
    assert LocalWaiter(("inference",)).wait(30, shutdown) is False
    assert time.monotonic() - begun < 5


def test_the_waiter_of_a_sqlite_store(eng: Engine) -> None:
    assert isinstance(make_waiter(QueueConfig(), eng), LocalWaiter)
    assert isinstance(make_waiter(QueueConfig(listen=False), eng), PollingWaiter)


# -- what an earlier process left -----------------------------------------------------------


def test_a_start_takes_over_what_was_left_running(tenant: Tenant) -> None:
    with begin() as conn:
        workers.register(conn, workers.NewWorker(helpers.WORKER, "inference", "host", "1", pool="inference"))
    _job(tenant)
    _job(tenant)
    queued = _job(tenant)
    left, cancelled = helpers.claim(), helpers.claim()
    with begin() as conn:
        jobs.cancel(conn, tenant.context, cancelled.id)
    assert recovery.take_over(3) == 2
    with begin() as conn:
        found = {job_id: jobs.get(conn, tenant.context, job_id) for job_id in (left.id, cancelled.id, queued)}
        assert workers.list_live(conn, 3600) == []
    states = {job_id: (job.status, job.lease_losses) for job_id, job in found.items() if job is not None}
    assert states == {left.id: ("queued", 1), cancelled.id: ("cancelled", 1), queued: ("queued", 0)}
    assert recovery.take_over(3) == 0


# -- doctor ---------------------------------------------------------------------------------


def test_doctor_checks_the_file(eng: Engine) -> None:
    results = doctor.database_checks("api", object())
    assert [r.name for r in results] == [
        "schema",
        "sqlite_version",
        "sqlite_journal",
        "sqlite_foreign_keys",
        "sqlite_integrity",
    ]
    assert {r.status for r in results} == {Status.PASS}


def test_doctor_finds_a_broken_reference(eng: Engine) -> None:
    with guard.unguarded(), eng.connect() as conn:
        raw = conn.connection.cursor()
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute(
            "INSERT INTO api_keys (id, tenant_id, name, prefix, key_hash, scopes, created_at) "
            "VALUES ('k', 'nobody', 'n', 'p', ?, '[]', '2026-01-01 00:00:00.000000')",
            ("0" * 64,),
        )
        raw.execute("PRAGMA foreign_keys=ON")
        raw.close()
    found = {r.name: r for r in doctor.database_checks("api", object())}
    assert found["sqlite_foreign_keys"].status is Status.FAIL
    assert "api_keys" in found["sqlite_foreign_keys"].detail

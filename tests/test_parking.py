"""A suspended tenant's queued jobs are parked (``store.repos.parking``): out of the claim's
index, back with their order on activation, and no job lost or let through around it."""

from __future__ import annotations

import asyncio
import threading
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update

from specivo_speech.core.ids import new_id
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import claiming, consumption, jobs, parking, purges, tenants
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.store.types import utc_after
from tests import helpers
from tests.conftest import Tenant, auth_headers
from tests.v1 import create_job, error, transcribe, upload

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]


def _job(tenant: Tenant, priority: int = 5, pool: str = "inference") -> uuid.UUID:
    with begin(tenant.context) as conn:
        return jobs.create(
            conn, tenant.context, jobs.NewJob(new_id(), {}, priority=priority, pool=pool, trace_parent=None)
        ).id


def _status(tenant: Tenant, status: str) -> None:
    with begin() as conn:
        assert tenants.set_status(conn, tenant.id, status)


def _claim() -> uuid.UUID | None:
    with begin() as conn:
        job = claiming.claim_next(conn, ("media", "inference"), claiming.Claimant(helpers.WORKER, 300))
    return job.id if job else None


def _parked(tenant: Tenant) -> set[uuid.UUID]:
    with guard.unguarded(), begin() as conn:
        mine = (jobs_table.c.tenant_id == tenant.id, jobs_table.c.parked_at.is_not(None))
        return set(conn.execute(select(jobs_table.c.id).where(*mine)).scalars())


def _run_after(tenant: Tenant) -> dict:
    with guard.unguarded(), begin() as conn:
        stmt = select(jobs_table.c.id, jobs_table.c.run_after).where(jobs_table.c.tenant_id == tenant.id)
        return dict(conn.execute(stmt).tuples().all())


class TestSuspendAndActivate:
    def test_order_and_backoff_come_back(self, north: Tenant, south: Tenant) -> None:
        low, high, backoff, aged = _job(north, 3), _job(north, 8), _job(north, 9), _job(north, 3)
        other = _job(south)
        helpers.set_run_after(backoff, -3600)
        helpers.set_run_after(aged, 600)
        before = _run_after(north)
        _status(north, "suspended")
        assert _parked(north) == {low, high, backoff, aged} and _parked(south) == set()
        assert [_claim(), _claim()] == [other, None]
        _status(north, "active")
        assert _parked(north) == set()
        moved = {(after - before[job]).total_seconds() for job, after in _run_after(north).items()}
        assert 0 < min(moved) and max(moved) - min(moved) < 0.005  # all by the time they were parked
        assert [_claim() for _ in range(4)] == [high, aged, low, None]  # the backoff still runs

    def test_parked_time_is_not_waiting(self, north: Tenant, south: Tenant) -> None:
        """Two days parked: what a job had waited before and what was left of a backoff are as
        they were, and the backlog does not pass another tenant's higher priority."""
        backlog, backoff, other = _job(north, 3), _job(north, 3), _job(south, 5)
        helpers.set_run_after(backlog, 120)
        helpers.set_run_after(backoff, -600)
        _status(north, "suspended")
        two_days = 2 * 86_400
        with guard.unguarded(), begin() as conn:
            for job, waited in ((backlog, two_days + 120), (backoff, two_days - 600)):
                times = {"parked_at": utc_after(-two_days), "run_after": utc_after(-waited)}
                conn.execute(update(jobs_table).where(jobs_table.c.id == job).values(**times))
        _status(north, "active")
        now, after = helpers.db_now(), _run_after(north)
        assert (now - after[backlog]).total_seconds() == pytest.approx(120, abs=5)
        assert (after[backoff] - now).total_seconds() == pytest.approx(600, abs=5)
        assert [_claim() for _ in range(3)] == [other, backlog, None]

    def test_running_and_finished_jobs_are_left_alone(self, north: Tenant) -> None:
        running = _job(north)
        assert _claim() == running
        _status(north, "suspended")
        assert _parked(north) == set()
        with begin(north.context) as conn:
            assert jobs.succeed(conn, north.context, running, worker_id=helpers.WORKER, result={})

    def test_twice_is_the_same_as_once(self, north: Tenant) -> None:
        job = _job(north)
        _status(north, "suspended")
        _status(north, "suspended")
        assert _parked(north) == {job}
        _status(north, "active")
        _status(north, "active")
        assert _claim() == job

    @pytest.mark.parametrize("way", ["hand_back", "hand_over", "failure", "lease"])
    def test_a_job_given_back_meanwhile_waits_and_is_not_lost(self, north: Tenant, way: str) -> None:
        """The worker takes no tenant lock, so the job comes back unparked: the claim still
        refuses it, and activation finds it claimable."""
        job = _job(north)
        assert _claim() == job
        _status(north, "suspended")
        with begin(north.context) as conn:
            if way == "hand_back":
                assert jobs.hand_back(conn, north.context, job, worker_id=helpers.WORKER)
            elif way == "hand_over":
                assert jobs.hand_over(conn, north.context, job, worker_id=helpers.WORKER, pool="media")
            elif way == "failure":
                failure = jobs.Failure({"code": "x"}, True, lambda _: 0)
                assert jobs.record_failure(conn, north.context, job, worker_id=helpers.WORKER, failure=failure)
            else:
                assert jobs.extend_lease(conn, north.context, job, worker_id=helpers.WORKER, lease_secs=-1)
        if way == "lease":
            with begin(north.context) as conn:
                assert jobs.recover_lease(conn, north.context, job, max_lease_losses=3, error={})
        assert _parked(north) == set() and _claim() is None
        _status(north, "active")
        assert _claim() == job

    def test_activation_wakes_each_pool_once(self, north: Tenant, monkeypatch) -> None:
        for pool in ("media", "inference", "media"):
            _job(north, pool=pool)
        _status(north, "suspended")
        woken: list[str] = []
        monkeypatch.setattr(parking, "wake", lambda _conn, pool: woken.append(pool))
        _status(north, "active")
        assert woken == ["inference", "media"]

    def test_activation_wakes_the_pool_of_a_job_given_back_meanwhile(self, north: Tenant, monkeypatch) -> None:
        job = _job(north, pool="media")
        assert _claim() == job
        _status(north, "suspended")
        with begin(north.context) as conn:
            assert jobs.hand_back(conn, north.context, job, worker_id=helpers.WORKER)
        woken: list[str] = []
        monkeypatch.setattr(parking, "wake", lambda _conn, pool: woken.append(pool))
        _status(north, "active")
        assert woken == ["media"]

    async def test_a_parked_job_can_be_cancelled(self, client: AsyncClient, north: Tenant) -> None:
        job = uuid.UUID((await create_job(client))["id"])
        _status(north, "suspended")
        with begin(north.context) as conn:
            outcome = jobs.cancel(conn, north.context, job)
        assert outcome is not None and outcome[0] == "cancelled"
        _status(north, "active")
        assert _claim() is None

    def test_a_purge_stops_parked_jobs(self, north: Tenant) -> None:
        _job(north)
        _status(north, "suspended")
        with begin(north.context) as conn:
            assert purges.stop_jobs(conn, north.context) == 0
            assert jobs.list_recent(conn, north.context)[0].status == "cancelled"

    def test_the_operators_counts(self, north: Tenant, south: Tenant) -> None:
        """Parked jobs stay in the count of queued jobs, never in the longest wait."""
        helpers.set_run_after(_job(north), 5000)
        helpers.set_run_after(_job(south), 100)
        _status(north, "suspended")
        with begin() as conn:
            load = jobs.load_by_pool(conn)["inference"]
        assert load.queued == 2
        assert 99 <= load.oldest_wait_secs(helpers.db_now()) < 1000

    def test_a_job_given_back_during_the_suspension_is_in_no_count(self, north: Tenant, south: Tenant) -> None:
        """It is unparked, and nobody can claim it: neither the pool's ceiling nor the longest
        wait counts it until the tenant is active again."""
        job = _job(north)
        assert _claim() == job
        _status(north, "suspended")
        with begin(north.context) as conn:
            assert jobs.hand_back(conn, north.context, job, worker_id=helpers.WORKER)
        helpers.set_run_after(job, 5000)

        def counts() -> tuple[int, bool]:
            with begin() as conn:
                load = jobs.load_by_pool(conn)["inference"]
                others = consumption.pool_queue(conn, "inference", south.id).other_tenants
            return others, (load.oldest_wait_secs(helpers.db_now()) or 0) > 1000

        assert counts() == (0, False)
        _status(north, "active")
        assert counts() == (1, True)


@pytest.mark.pg_only
def test_the_claim_reads_no_parked_job(north: Tenant, south: Tenant) -> None:
    """20 000 parked jobs ahead of the one claimable job: one index entry is read."""
    template, job = _job(north, 9), _job(south, 0)
    with guard.unguarded(), begin() as conn:
        conn.execute(
            text(
                "INSERT INTO jobs (id, tenant_id, type, pool, priority, request, created_at, updated_at) "
                "SELECT gen_random_uuid(), tenant_id, type, pool, 9, request, now(), now() "
                "FROM jobs, generate_series(1, 20000) WHERE id = :id"
            ),
            {"id": template},
        )
    _status(north, "suspended")
    with guard.unguarded(), begin() as conn:
        conn.execute(text("ANALYZE jobs"))
        stmt = claiming._claimable(claiming.Lane("inference"))
        sql = stmt.compile(conn, compile_kwargs={"literal_binds": True})
        plan = "\n".join(conn.execute(text(f"EXPLAIN (ANALYZE, COSTS OFF) {sql}")).scalars())
    assert "Index Scan using ix_jobs_claim" in plan and "Sort" not in plan, plan
    assert "Rows Removed by Filter" not in plan and "Rows Removed by Join Filter" not in plan, plan
    assert _claim() == job


class TestRaces:
    """Each test holds one side's transaction open until the other side waits for it."""

    async def test_a_submit_that_waits_for_the_suspension_is_refused(self, client: AsyncClient, north: Tenant) -> None:
        file_id = (await upload(client))["id"]
        with begin() as conn:
            tenants.set_status(conn, north.id, "suspended")
            submit = asyncio.create_task(transcribe(client, file_id))  # its key passed: not committed yet
            await asyncio.sleep(0.5)
            assert not submit.done()
        assert error(await submit, 401)["code"] == "unauthorized"
        assert _run_after(north) == {}

    async def test_a_retry_that_waits_for_the_suspension_is_refused(self, client: AsyncClient, north: Tenant) -> None:
        job = (await create_job(client))["id"]
        helpers.fail(helpers.claim())
        with begin() as conn:
            tenants.set_status(conn, north.id, "suspended")
            retry = asyncio.create_task(client.post(f"/v1/jobs/{job}/retry", headers=auth_headers()))
            await asyncio.sleep(0.5)
            assert not retry.done()
        assert error(await retry, 401)["code"] == "unauthorized"
        with begin(north.context) as conn:
            found = jobs.get(conn, north.context, uuid.UUID(job))
        assert found is not None and found.status == "failed"

    @pytest.mark.parametrize("how", ["submit", "retry"])
    def test_a_suspension_that_waits_for_the_job_parks_it(self, north: Tenant, how: str) -> None:
        failed = _job(north)
        if how == "retry":
            assert _claim() == failed
            helpers.fail(_row(north, failed))
        suspend = threading.Thread(target=_status, args=(north, "suspended"))
        with begin(north.context) as conn:
            tenants.get_own(conn, north.context, lock=True)
            if how == "retry":
                assert jobs.retry(conn, north.context, failed) is not None
            else:
                jobs.create(conn, north.context, jobs.NewJob(new_id(), {}, pool="inference", trace_parent=None))
            suspend.start()
            suspend.join(timeout=0.5)
            assert suspend.is_alive()  # it waits for the tenant's row
        suspend.join(timeout=15)
        assert len(_parked(north)) == (1 if how == "retry" else 2)
        assert _claim() is None
        _status(north, "active")
        assert _claim() is not None

    async def test_many_submits_around_suspensions(
        self, client: AsyncClient, north: Tenant, test_settings, monkeypatch
    ) -> None:
        """Whatever the interleaving: nothing is claimable while suspended, and every job
        answered 202 is claimable once the tenant is active again."""
        monkeypatch.setattr(test_settings, "auth_failures_per_minute", 0)  # many 401s are the point
        file_id = (await upload(client))["id"]
        accepted: list[str] = []

        async def submit() -> None:
            for _ in range(5):
                resp = await transcribe(client, file_id)
                assert resp.status_code in (202, 401), resp.text
                if resp.status_code == 202:
                    accepted.append(resp.json()["id"])

        async def flip() -> None:
            for status in ("suspended", "active") * 4:
                await asyncio.to_thread(_status, north, status)
                await asyncio.sleep(0.01)

        await asyncio.gather(flip(), *(submit() for _ in range(4)))
        await asyncio.to_thread(_status, north, "suspended")
        assert _claim() is None
        await asyncio.to_thread(_status, north, "active")
        claimed = []
        while (job := _claim()) is not None:
            claimed.append(str(job))
        assert sorted(claimed) == sorted(accepted) and _parked(north) == set()


def _row(tenant: Tenant, job_id: uuid.UUID):
    with begin(tenant.context) as conn:
        job = jobs.get(conn, tenant.context, job_id)
    assert job is not None
    return job

"""The queue in the jobs table: claim order, leases, failures, recovery, constraints."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import IntegrityError

from specivo_speech.core.ids import new_id
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import jobs, tenants
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.store.tables import tenants as tenants_table
from tests import helpers
from tests.conftest import Tenant

OTHER_WORKER = uuid.UUID("01900000-0000-7000-8000-000000000002")


def _job(tenant: Tenant, priority: int = 5, max_attempts: int = 3, pool: str = "default") -> uuid.UUID:
    with begin() as conn:
        return jobs.create(
            conn,
            tenant.context,
            jobs.NewJob(id=new_id(), request={}, priority=priority, max_attempts=max_attempts, pool=pool),
        ).id


def _get(tenant: Tenant, job_id: uuid.UUID):
    with begin() as conn:
        job = jobs.get(conn, tenant.context, job_id)
    assert job is not None
    return job


def _expire_leases() -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(
            update(jobs_table)
            .where(jobs_table.c.status == "running")
            .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )


def _claim_or_none(worker: uuid.UUID = helpers.WORKER):
    with begin() as conn:
        return jobs.claim_next(conn, pool="default", worker_id=worker, lease_secs=300)


class TestClaim:
    def test_priority_then_age(self, north: Tenant, south: Tenant) -> None:
        old_low, high, new_low = _job(north, 3), _job(south, 8), _job(north, 3)
        assert [helpers.claim().id for _ in range(3)] == [high, old_low, new_low]
        assert _claim_or_none() is None

    def test_other_pools_and_future_jobs_wait(self, north: Tenant) -> None:
        _job(north, pool="gpu")
        later = _job(north)
        with guard.unguarded(), begin() as conn:
            conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == later)
                .values(run_after=datetime.now(UTC) + timedelta(hours=1))
            )
        assert _claim_or_none() is None

    def test_a_suspended_tenants_jobs_wait_and_resume_on_activate(self, north: Tenant, south: Tenant) -> None:
        from specivo_speech.store.repos import tenants

        waiting, other = _job(north, priority=9), _job(south)
        with begin() as conn:
            tenants.set_status(conn, north.id, "suspended")
        assert helpers.claim().id == other
        assert _claim_or_none() is None
        assert _get(north, waiting).status == "queued"
        with begin() as conn:
            tenants.set_status(conn, north.id, "active")
        assert helpers.claim().id == waiting

    def test_a_claim_sets_the_lease(self, north: Tenant) -> None:
        _job(north)
        job = helpers.claim()
        assert (job.status, job.claimed_by) == ("running", helpers.WORKER)
        assert job.lease_expires_at is not None and job.started_at is not None
        assert timedelta(seconds=290) < job.lease_expires_at - datetime.now(UTC) < timedelta(seconds=310)

    def test_concurrent_workers_never_take_the_same_job(self, north: Tenant) -> None:
        for _ in range(20):
            _job(north)
        taken: list[uuid.UUID] = []
        lock = threading.Lock()

        def work() -> None:
            worker = new_id()
            while (job := _claim_or_none(worker)) is not None:
                with lock:
                    taken.append(job.id)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert len(taken) == len(set(taken)) == 20


class TestLease:
    def test_the_owner_extends_it_others_do_not(self, north: Tenant) -> None:
        _job(north)
        job = helpers.claim()
        with begin() as conn:
            assert jobs.extend_lease(conn, north.context, job.id, worker_id=helpers.WORKER, lease_secs=600)
            assert not jobs.extend_lease(conn, north.context, job.id, worker_id=OTHER_WORKER, lease_secs=600)
        assert _get(north, job.id).lease_expires_at - datetime.now(UTC) > timedelta(seconds=590)

    def test_an_expired_lease_returns_the_job(self, north: Tenant) -> None:
        _job(north)
        job = helpers.claim()
        _expire_leases()
        with begin() as conn:
            (recovered,) = jobs.recover_expired(conn)
        assert (recovered.id, recovered.status, recovered.attempts) == (job.id, "queued", 1)
        after = _get(north, job.id)
        assert (after.claimed_by, after.lease_expires_at, after.error["code"]) == (None, None, "interrupted")
        # the old owner can change nothing any more
        with begin() as conn:
            assert not jobs.succeed(conn, north.context, job.id, worker_id=helpers.WORKER, result={})
        assert helpers.claim(OTHER_WORKER).id == job.id

    def test_the_last_attempt_fails_for_good(self, north: Tenant) -> None:
        _job(north, max_attempts=1)
        helpers.claim()
        _expire_leases()
        with begin() as conn:
            (recovered,) = jobs.recover_expired(conn)
        assert recovered.status == "failed"
        assert _get(north, recovered.id).finished_at is not None

    def test_a_live_lease_is_left_alone(self, north: Tenant) -> None:
        _job(north)
        helpers.claim()
        with begin() as conn:
            assert jobs.recover_expired(conn) == []


class TestFailure:
    def test_a_retryable_failure_waits_the_backoff(self, north: Tenant) -> None:
        job_id = _job(north)
        helpers.claim()
        tenant = north.context
        failure = jobs.Failure(error={"code": "Boom"}, retryable=True, backoff=lambda n: 60 * 2**n)
        with begin() as conn:
            outcome = jobs.record_failure(conn, tenant, job_id, worker_id=helpers.WORKER, failure=failure)
        assert outcome == jobs.FailureOutcome("queued", 1, 60)
        job = _get(north, job_id)
        assert job.status == "queued" and job.run_after > datetime.now(UTC) + timedelta(seconds=55)
        assert _claim_or_none() is None

    def test_a_permanent_failure_fails_at_once(self, north: Tenant) -> None:
        job_id = _job(north)
        assert helpers.fail(helpers.claim(), retryable=False) == jobs.FailureOutcome("failed", 1, None)
        assert _get(north, job_id).status == "failed"

    def test_the_last_attempt_fails(self, north: Tenant) -> None:
        _job(north, max_attempts=2)
        outcome = helpers.fail(helpers.claim(), retryable=True)
        assert outcome is not None and outcome.status == "queued"
        assert helpers.fail(helpers.claim(), retryable=True) == jobs.FailureOutcome("failed", 2, None)

    def test_a_worker_that_lost_the_job_records_nothing(self, north: Tenant) -> None:
        _job(north)
        job = helpers.claim()
        assert helpers.fail(job, worker_id=OTHER_WORKER) is None
        assert _get(north, job.id).status == "running"


class TestConstraints:
    """The claim columns agree with the status in both directions."""

    @pytest.mark.parametrize(
        "values",
        [
            {"status": "running"},
            {"claimed_by": helpers.WORKER},
            {"lease_expires_at": datetime.now(UTC)},
            {"status": "running", "claimed_by": helpers.WORKER},
            {"attempts": -1},
            {"attempts": 4},
            {"max_attempts": 0},
            {"status": "succeeded"},
            {"finished_at": datetime.now(UTC)},
            {"priority": 10},
            {"status": "paused"},
        ],
        ids=lambda v: ",".join(v),
    )
    def test_inconsistent_rows_are_refused(self, north: Tenant, values: dict) -> None:
        job_id = _job(north)
        with pytest.raises(IntegrityError), guard.unguarded(), begin() as conn:
            conn.execute(update(jobs_table).where(jobs_table.c.id == job_id).values(**values))


class TestTenants:
    def test_a_deleted_tenant_is_a_scrubbed_tombstone(self, north: Tenant) -> None:
        with begin() as conn:
            assert tenants.mark_deleted(conn, north.id)
            assert tenants.get_by_name(conn, "north") is None
            reused = tenants.create(conn, name="north")
        with guard.unguarded(), begin() as conn:
            row = conn.execute(select(tenants_table).where(tenants_table.c.id == north.id)).mappings().one()
        assert (row["name"], row["status"]) == (f"deleted-{north.id}", "deleted")
        assert (row["policy"], row["quotas"], row["retention"], row["default_language"]) == ({}, {}, {}, None)
        assert reused.id != north.id

    def test_suspend_and_activate_only(self, north: Tenant, db: Engine) -> None:
        with begin() as conn:
            with pytest.raises(ValueError):
                tenants.set_status(conn, north.id, "deleted")
            assert tenants.set_status(conn, north.id, "suspended")
            assert tenants.get(conn, north.id).status == "suspended"  # ty: ignore[missing-union-attribute]

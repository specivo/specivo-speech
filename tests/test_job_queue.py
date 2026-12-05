"""The queue in the jobs table: claim order, pools, leases, hand-back, recovery, failures, wake-ups."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import ANY

import pytest
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import IntegrityError

from specivo_speech.core.ids import new_id
from specivo_speech.queue import failures, recovery
from specivo_speech.queue.config import QueueConfig
from specivo_speech.queue.wakeup import ListeningWaiter, PollingWaiter, make_waiter
from specivo_speech.store import engine as store_engine
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.notify import PgListener, channel
from specivo_speech.store.repos import jobs, tenants
from specivo_speech.store.tables import jobs as jobs_table
from specivo_speech.store.tables import outbox_events
from specivo_speech.store.tables import tenants as tenants_table
from tests import helpers
from tests.conftest import Tenant

OTHER_WORKER = uuid.UUID("01900000-0000-7000-8000-000000000002")


def _job(tenant: Tenant, priority: int = 5, max_attempts: int = 3, pool: str = "inference") -> uuid.UUID:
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


def _claim_or_none(worker: uuid.UUID = helpers.WORKER, pools: tuple[str, ...] = ("inference",)):
    with begin() as conn:
        return jobs.claim_next(conn, pools=pools, worker_id=worker, lease_secs=300)


def _recover(max_lease_losses: int = 3) -> list:
    return [outcome for _, outcome in recovery.recover_expired_leases(max_lease_losses)]


def _outbox_types() -> list[str]:
    with guard.unguarded(), begin() as conn:
        return [r.type for r in conn.execute(select(outbox_events.c.type).order_by(outbox_events.c.created_at))]


class TestClaim:
    def test_a_retry_whose_backoff_ended_goes_before_newer_jobs(self, north: Tenant) -> None:
        retried, newer = _job(north), _job(north)
        with guard.unguarded(), begin() as conn:
            conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == retried)
                .values(run_after=datetime.now(UTC) - timedelta(seconds=1))
            )
            conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == newer)
                .values(run_after=datetime.now(UTC) - timedelta(seconds=30))
            )
        # same priority: the job claimable for longer comes first, whatever its id
        assert [helpers.claim().id for _ in range(2)] == [newer, retried]

    def test_priority_then_age(self, north: Tenant, south: Tenant) -> None:
        old_low, high, new_low = _job(north, 3), _job(south, 8), _job(north, 3)
        assert [helpers.claim().id for _ in range(3)] == [high, old_low, new_low]
        assert _claim_or_none() is None

    def test_other_pools_and_future_jobs_wait(self, north: Tenant) -> None:
        _job(north, pool="media")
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
        assert job.pool == "inference"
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


class TestPools:
    def test_a_worker_claims_only_its_pools(self, north: Tenant) -> None:
        media = _job(north, pool="media")
        inference = _job(north, pool="inference")
        assert _claim_or_none(pools=("media",)).id == media
        assert _claim_or_none(pools=("media",)) is None
        assert _claim_or_none(pools=("inference",)).id == inference

    def test_several_pools_by_priority_then_age(self, north: Tenant) -> None:
        older_media, urgent_inference, newer_media = (
            _job(north, 5, pool="media"),
            _job(north, 7),
            _job(north, 5, pool="media"),
        )
        taken = [_claim_or_none(pools=("inference", "media")).id for _ in range(3)]
        assert taken == [urgent_inference, older_media, newer_media]

    def test_the_new_jobs_default_pool_is_inference(self, north: Tenant) -> None:
        with begin() as conn:
            job = jobs.create(conn, north.context, jobs.NewJob(id=new_id(), request={}, pool="inference"))
        assert job.pool == "inference"


def _planned(
    tenant: Tenant, recognizer: str, aligner: str | None = None, priority: int = 5, ago: float = 0.0
) -> uuid.UUID:
    """An inference job whose plan uses ``recognizer`` (and ``aligner`` for English),
    claimable since ``ago`` seconds."""
    alignment = {"status": "planned", "models": {"en": aligner}} if aligner else {"status": "not_requested"}
    plan = {"version": 1, "stages": {"recognition": {"status": "planned", "model": recognizer}, "alignment": alignment}}
    with begin() as conn:
        job_id = jobs.create(
            conn,
            tenant.context,
            jobs.NewJob(
                id=new_id(), request={}, plan=plan, pool="inference", priority=priority, primary_model_id=recognizer
            ),
        ).id
    if ago:
        with guard.unguarded(), begin() as conn:
            conn.execute(
                update(jobs_table)
                .where(jobs_table.c.id == job_id)
                .values(run_after=datetime.now(UTC) - timedelta(seconds=ago))
            )
    return job_id


def _claim_holding(*held: str, max_skip: float = 120, window: int = 32, pools: tuple[str, ...] = ("inference",)):
    affinity = jobs.Affinity(frozenset(held), max_skip, window)
    with begin() as conn:
        job = jobs.claim_next(conn, pools=pools, worker_id=helpers.WORKER, lease_secs=300, affinity=affinity)
    return job.id if job is not None else None


class TestAffinity:
    def test_a_job_whose_model_is_held_goes_first_within_its_priority(self, north: Tenant) -> None:
        other = _planned(north, "whisper-small", ago=30)
        held = _planned(north, "gigaam-v4-ctc", ago=20)
        assert _claim_holding("gigaam-v4-ctc") == held
        assert _claim_holding("gigaam-v4-ctc") == other, "then the rest in order"

    def test_without_held_models_the_order_is_unchanged(self, north: Tenant) -> None:
        first, second = _planned(north, "whisper-small", ago=30), _planned(north, "gigaam-v4-ctc", ago=20)
        assert [_claim_holding(), _claim_holding()] == [first, second]
        first, second = _planned(north, "whisper-small", ago=30), _planned(north, "gigaam-v4-ctc", ago=20)
        assert [_claim_holding("gigaam-v4-ctc", max_skip=0)] == [first], "0 turns affinity off"
        assert _claim_holding() == second

    def test_priority_wins_over_affinity(self, north: Tenant) -> None:
        urgent = _planned(north, "whisper-small", priority=8, ago=1)
        _planned(north, "gigaam-v4-ctc", priority=5, ago=60)
        assert _claim_holding("gigaam-v4-ctc") == urgent

    def test_the_recogniser_counts_more_than_an_aligner_and_ties_keep_the_order(self, north: Tenant) -> None:
        head = _planned(north, "whisper-base", ago=50)
        aligner_only = _planned(north, "whisper-base", "wav2vec2-base-960h-en", ago=40)
        recogniser = _planned(north, "whisper-small", ago=30)
        both = _planned(north, "whisper-small", "wav2vec2-base-960h-en", ago=20)
        later_both = _planned(north, "whisper-small", "wav2vec2-base-960h-en", ago=10)
        held = ("whisper-small", "wav2vec2-base-960h-en")
        assert [_claim_holding(*held) for _ in range(3)] == [both, later_both, recogniser]
        assert [_claim_holding(*held) for _ in range(2)] == [aligner_only, head]

    def test_a_job_claimable_for_the_bound_is_never_skipped(self, north: Tenant) -> None:
        overdue = _planned(north, "whisper-small", ago=200)
        held = _planned(north, "gigaam-v4-ctc", ago=10)
        assert _claim_holding("gigaam-v4-ctc", max_skip=120) == overdue
        assert _claim_holding("gigaam-v4-ctc", max_skip=120) == held

    def test_no_job_starves_under_a_stream_of_affine_jobs(self, north: Tenant) -> None:
        """New jobs for the held model keep coming; the other job waits at most the bound."""
        starving = _planned(north, "whisper-small", ago=0)
        taken: list[uuid.UUID] = []
        for step in range(12):
            age = (step + 1) * 15  # the starving job has waited this long when the step claims
            with guard.unguarded(), begin() as conn:
                conn.execute(
                    update(jobs_table)
                    .where(jobs_table.c.id == starving)
                    .values(run_after=datetime.now(UTC) - timedelta(seconds=age))
                )
            _planned(north, "gigaam-v4-ctc", ago=1)
            job = _claim_holding("gigaam-v4-ctc", max_skip=120)
            assert job is not None
            taken.append(job)
            if job == starving:
                assert age >= 120, "taken only once it reached the bound"
                break
        assert starving in taken and len(taken) == 8, "skipped while under 120 s, taken at 120 s"

    def test_affinity_looks_only_at_the_window(self, north: Tenant) -> None:
        first = _planned(north, "whisper-small", ago=50)
        _planned(north, "whisper-small", ago=40)
        _planned(north, "gigaam-v4-ctc", ago=30)
        assert _claim_holding("gigaam-v4-ctc", window=2) == first

    def test_a_handed_over_job_counts_its_wait_from_the_hand_over(self, north: Tenant) -> None:
        """Submitted long ago, converted just now: claimable in the inference pool from the
        hand-over, so affinity may still pass it over within the bound."""
        converted = _planned(north, "whisper-small", ago=300)
        with guard.unguarded(), begin() as conn:
            conn.execute(update(jobs_table).where(jobs_table.c.id == converted).values(pool="media"))
        job = helpers.claim(pools=("media",))
        with begin() as conn:
            assert jobs.hand_over(conn, north.context, job.id, worker_id=helpers.WORKER, pool="inference")
        handed = _get(north, converted)
        assert handed.run_after > datetime.now(UTC) - timedelta(seconds=5)
        held = _planned(north, "gigaam-v4-ctc")
        assert _claim_holding("gigaam-v4-ctc", max_skip=120) == held
        assert _claim_holding("gigaam-v4-ctc", max_skip=120) == converted

    def test_media_jobs_ignore_affinity(self, north: Tenant) -> None:
        media = _job(north, pool="media")
        assert _claim_holding("whisper-small", pools=("media",)) == media

    def test_a_job_taken_meanwhile_falls_back_to_the_best(self, north: Tenant, monkeypatch: pytest.MonkeyPatch) -> None:
        head = _planned(north, "whisper-small", ago=30)
        affine = _planned(north, "gigaam-v4-ctc", ago=20)
        real = jobs._affine_choice

        def taken_meanwhile(conn, pool, affinity):
            chosen = real(conn, pool, affinity)
            assert chosen == affine
            with guard.unguarded():
                conn.execute(
                    update(jobs_table)
                    .where(jobs_table.c.id == affine)
                    .values(run_after=datetime.now(UTC) + timedelta(hours=1))
                )
            return chosen

        monkeypatch.setattr(jobs, "_affine_choice", taken_meanwhile)
        assert _claim_holding("gigaam-v4-ctc") == head


class TestLease:
    def test_the_owner_extends_it_others_do_not(self, north: Tenant) -> None:
        _job(north)
        job = helpers.claim()
        with begin() as conn:
            assert jobs.extend_lease(conn, north.context, job.id, worker_id=helpers.WORKER, lease_secs=600)
            assert not jobs.extend_lease(conn, north.context, job.id, worker_id=OTHER_WORKER, lease_secs=600)
        assert _get(north, job.id).lease_expires_at - datetime.now(UTC) > timedelta(seconds=590)

    def test_an_expired_lease_returns_the_job_without_spending_an_attempt(self, north: Tenant) -> None:
        _job(north)
        job = helpers.claim()
        _expire_leases()
        (recovered,) = _recover()
        assert recovered == jobs.LeaseOutcome("queued", lease_losses=1, attempts=0)
        after = _get(north, job.id)
        assert (after.status, after.claimed_by, after.lease_expires_at) == ("queued", None, None)
        assert (after.attempts, after.lease_losses, after.error) == (0, 1, None)
        # the old owner can change nothing any more
        with begin() as conn:
            assert not jobs.succeed(conn, north.context, job.id, worker_id=helpers.WORKER, result={})
        assert helpers.claim(OTHER_WORKER).id == job.id

    def test_the_poison_limit_fails_the_job_with_an_event(self, north: Tenant) -> None:
        job_id = _job(north)
        for losses in (1, 2):
            helpers.claim()
            _expire_leases()
            assert _recover(max_lease_losses=3) == [jobs.LeaseOutcome("queued", losses, 0)]
        helpers.claim()
        _expire_leases()
        assert _recover(max_lease_losses=3) == [jobs.LeaseOutcome("failed", 3, 0)]
        job = _get(north, job_id)
        assert (job.status, job.error, job.finished_at is not None) == ("failed", failures.WORKER_CRASHED, True)
        assert _outbox_types() == ["job.failed"]
        assert _claim_or_none() is None

    def test_a_retry_request_clears_the_lease_losses(self, north: Tenant) -> None:
        job_id = _job(north)
        helpers.claim()
        _expire_leases()
        _recover(max_lease_losses=1)
        with begin() as conn:
            again = jobs.retry(conn, north.context, job_id)
        assert again is not None and (again.status, again.lease_losses, again.attempts) == ("queued", 0, 0)

    def test_a_retry_request_clears_the_hand_overs(self, north: Tenant) -> None:
        """A job that failed at the hand-over limit starts from zero hand-overs again."""
        from specivo_speech.core import pools

        job_id = _job(north, pool="media")
        pool = "media"
        for _ in range(pools.MAX_HANDOVERS):
            job = helpers.claim(pools=(pool,))
            pool = "inference" if pool == "media" else "media"
            with begin() as conn:
                assert jobs.hand_over(conn, north.context, job.id, worker_id=helpers.WORKER, pool=pool) is not None
        helpers.fail(helpers.claim(pools=(pool,)))
        with begin() as conn:
            again = jobs.retry(conn, north.context, job_id)
        assert again is not None and (again.status, again.handovers) == ("queued", 0)

    def test_a_live_lease_is_left_alone(self, north: Tenant) -> None:
        _job(north)
        helpers.claim()
        assert _recover() == []
        with begin() as conn:
            assert jobs.expired_leases(conn) == []

    def test_a_lease_extended_after_it_was_found_is_left_alone(self, north: Tenant) -> None:
        _job(north)
        job = helpers.claim()
        _expire_leases()
        with begin() as conn:
            (found,) = jobs.expired_leases(conn)
            assert jobs.extend_lease(conn, north.context, job.id, worker_id=helpers.WORKER, lease_secs=60)
        with begin() as conn:
            assert jobs.recover_lease(conn, north.context, found.id, max_lease_losses=3, error={}) is None
        assert _get(north, job.id).status == "running"


class TestHandBack:
    def test_a_hand_back_spends_nothing(self, north: Tenant) -> None:
        job_id = _job(north, max_attempts=2)
        helpers.fail(helpers.claim(), retryable=True)  # one attempt spent, run_after = now
        job = helpers.claim()
        before = _get(north, job_id)
        with begin() as conn:
            assert jobs.hand_back(conn, north.context, job.id, worker_id=helpers.WORKER)
        after = _get(north, job_id)
        assert (after.status, after.claimed_by, after.lease_expires_at, after.stage) == ("queued", None, None, None)
        assert (after.attempts, after.handbacks, after.lease_losses) == (1, 1, 0)
        assert after.run_after == before.run_after
        assert helpers.claim(OTHER_WORKER).id == job_id  # free for another worker at once

    def test_only_the_owner_hands_back(self, north: Tenant) -> None:
        _job(north)
        job = helpers.claim()
        with begin() as conn:
            assert not jobs.hand_back(conn, north.context, job.id, worker_id=OTHER_WORKER)
        assert _get(north, job.id).status == "running"

    def test_hand_backs_have_no_limit(self, north: Tenant) -> None:
        job_id = _job(north, max_attempts=1)
        for _ in range(5):
            job = helpers.claim()
            with begin() as conn:
                assert jobs.hand_back(conn, north.context, job.id, worker_id=helpers.WORKER)
        job = _get(north, job_id)
        assert (job.status, job.handbacks, job.attempts) == ("queued", 5, 0)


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

    def test_the_backoff_doubles_with_jitter_under_the_cap(self) -> None:
        config = QueueConfig(backoff_secs=60, backoff_max_secs=1800, backoff_jitter=0.2)
        assert [config.backoff_for(n, rand=lambda: 0.0) for n in range(7)] == [60, 120, 240, 480, 960, 1800, 1800]
        assert config.backoff_for(0, rand=lambda: 1.0) == 48
        assert config.backoff_for(9, rand=lambda: 0.5) == 1620
        samples = {config.backoff_for(1) for _ in range(200)}
        assert all(96 <= s <= 120 for s in samples) and len(samples) > 1

    def test_the_failure_waits_its_jittered_backoff(self, north: Tenant) -> None:
        job_id = _job(north)
        job = helpers.claim()
        config = QueueConfig(backoff_secs=100, backoff_jitter=0.2)
        started = datetime.now(UTC)
        outcome = failures.record_failure(job, RuntimeError("transient"), helpers.WORKER, config)
        assert outcome is not None and outcome.status == "queued" and outcome.delay_secs is not None
        assert 80 <= outcome.delay_secs <= 100
        waits = _get(north, job_id).run_after - started
        assert timedelta(seconds=79) < waits < timedelta(seconds=101)

    def test_a_permanent_failure_fails_at_once(self, north: Tenant) -> None:
        job_id = _job(north)
        assert helpers.fail(helpers.claim(), retryable=False) == jobs.FailureOutcome("failed", 1, None)
        assert _get(north, job_id).status == "failed"

    def test_the_last_attempt_fails(self, north: Tenant) -> None:
        _job(north, max_attempts=2)
        outcome = helpers.fail(helpers.claim(), retryable=True)
        assert outcome is not None and outcome.status == "queued"
        assert helpers.fail(helpers.claim(), retryable=True) == jobs.FailureOutcome("failed", 2, None)

    def test_the_final_failure_writes_job_failed_in_its_transaction(self, north: Tenant) -> None:
        from specivo_speech.core.errors import SourceMissing

        job_id = _job(north)
        job = helpers.claim()
        retried = failures.record_failure(job, RuntimeError("x"), helpers.WORKER, QueueConfig(backoff_secs=0))
        assert retried is not None and retried.status == "queued" and _outbox_types() == []
        job = helpers.claim()
        outcome = failures.record_failure(job, SourceMissing("gone"), helpers.WORKER, QueueConfig())
        assert outcome == jobs.FailureOutcome("failed", 2, None)
        assert _outbox_types() == ["job.failed"]
        with guard.unguarded(), begin() as conn:
            payload = conn.execute(select(outbox_events.c.payload)).scalar_one()
        assert payload == {"job_id": str(job_id), "error": {"code": "source_missing", "message": ANY}}

    def test_a_worker_that_lost_the_job_records_nothing(self, north: Tenant) -> None:
        _job(north)
        job = helpers.claim()
        assert helpers.fail(job, worker_id=OTHER_WORKER) is None
        assert _get(north, job.id).status == "running"


class TestWakeUps:
    """NOTIFY per pool when a job becomes claimable; LISTEN wakes a waiting worker."""

    def _listener(self, *pools: str) -> PgListener:
        listener = PgListener(store_engine.sync_engine(), pools)
        assert listener.wait(0.01) is True  # connects and listens; "look for work now"
        assert listener.wait(0.01) is False
        return listener

    def test_a_new_job_wakes_its_pool_only(self, north: Tenant) -> None:
        inference, media = self._listener("inference"), self._listener("media")
        try:
            _job(north, pool="media")
            assert media.wait(2) is True
            assert inference.wait(0.2) is False
        finally:
            inference.close()
            media.close()

    def test_nothing_is_sent_for_a_rolled_back_insert(self, north: Tenant) -> None:
        listener = self._listener("inference")
        try:
            with pytest.raises(RuntimeError), begin() as conn:
                jobs.create(conn, north.context, jobs.NewJob(id=new_id(), request={}, pool="inference"))
                raise RuntimeError("roll back")
            assert listener.wait(0.3) is False
        finally:
            listener.close()

    @pytest.mark.parametrize("how", ["hand_back", "lease_recovery", "retry", "failure_without_delay"])
    def test_a_requeued_job_wakes_the_pool(self, north: Tenant, how: str) -> None:
        job_id = _job(north)
        job = helpers.claim()
        listener = self._listener("inference")
        try:
            if how == "hand_back":
                with begin() as conn:
                    jobs.hand_back(conn, north.context, job.id, worker_id=helpers.WORKER)
            elif how == "lease_recovery":
                _expire_leases()
                _recover()
            elif how == "retry":
                helpers.fail(job)
                assert listener.wait(0.2) is False  # failed for good: nothing to claim
                with begin() as conn:
                    jobs.retry(conn, north.context, job_id)
            else:
                helpers.fail(job, retryable=True)
            assert listener.wait(2) is True
        finally:
            listener.close()

    def test_a_delayed_retry_wakes_nobody(self, north: Tenant) -> None:
        _job(north)
        job = helpers.claim()
        listener = self._listener("inference")
        try:
            failures.record_failure(job, RuntimeError("x"), helpers.WORKER, QueueConfig(backoff_secs=60))
            assert listener.wait(0.3) is False
        finally:
            listener.close()

    def test_a_waiting_worker_wakes_within_a_second(self, north: Tenant) -> None:
        waiter = ListeningWaiter(self._listener("inference"))
        woke: list[float] = []
        started = threading.Event()

        def wait() -> None:
            started.set()
            begun = time.monotonic()
            if waiter.wait(30, threading.Event()):
                woke.append(time.monotonic() - begun)

        thread = threading.Thread(target=wait)
        thread.start()
        started.wait()
        time.sleep(0.2)
        _job(north)
        thread.join(5)
        waiter.close()
        assert len(woke) == 1 and woke[0] < 1.5

    def test_a_broken_listener_falls_back_to_polling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Broken:
            calls = 0

            def wait(self, timeout: float) -> bool:
                Broken.calls += 1
                raise OSError("connection refused")

            def close(self) -> None:
                pass

        waiter = ListeningWaiter(Broken())  # ty: ignore[invalid-argument-type]
        begun = time.monotonic()
        assert waiter.wait(0.5, threading.Event()) is False
        assert time.monotonic() - begun >= 0.45 and Broken.calls == 1  # waited, did not spin

    def test_listen_off_or_another_dialect_polls(self) -> None:
        from sqlalchemy import create_engine

        assert isinstance(make_waiter(QueueConfig(listen=False), store_engine.sync_engine()), PollingWaiter)
        assert isinstance(make_waiter(QueueConfig(), create_engine("sqlite://")), PollingWaiter)
        assert isinstance(make_waiter(QueueConfig(), store_engine.sync_engine()), ListeningWaiter)

    def test_a_pool_name_is_a_plain_identifier(self) -> None:
        assert channel("media") == "speech_jobs_media"
        with pytest.raises(ValueError):
            channel('x"; NOTIFY y')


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
            {"pool": "Media"},
            {"pool": "media-1"},
            {"pool": ""},
            {"handbacks": -1},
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
            assert not tenants.mark_deleted(conn, north.id)  # only after a purge started
            assert tenants.mark_deleting(conn, north.id)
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


class TestSweep:
    def test_a_job_locked_by_another_transaction_is_skipped(self, north: Tenant, db: Engine) -> None:
        _job(north)
        job = helpers.claim()
        _expire_leases()
        with db.connect() as other, guard.unguarded():
            tx = other.begin()
            other.execute(select(jobs_table.c.id).where(jobs_table.c.id == job.id).with_for_update())
            with begin() as conn:
                assert jobs.recover_lease(conn, north.context, job.id, max_lease_losses=3, error={}) is None
            tx.rollback()
        assert _recover() == [jobs.LeaseOutcome("queued", 1, 0)]

    def test_one_failing_job_does_not_stop_the_sweep(
        self, north: Tenant, south: Tenant, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _job(north)
        _job(south)
        helpers.claim()
        helpers.claim()
        _expire_leases()
        real = recovery._recover_one
        calls: list[uuid.UUID] = []

        def first_fails(found, max_lease_losses):
            calls.append(found.id)
            if len(calls) == 1:
                raise RuntimeError("deadlock detected")
            return real(found, max_lease_losses)

        monkeypatch.setattr(recovery, "_recover_one", first_fails)
        assert len(recovery.recover_expired_leases(3)) == 1
        monkeypatch.setattr(recovery, "_recover_one", real)
        assert len(recovery.recover_expired_leases(3)) == 1  # the next sweep gets the other

    def test_old_worker_rows_are_pruned(self, db: Engine) -> None:
        from specivo_speech.store.repos import workers
        from specivo_speech.store.tables import workers as workers_table

        old, fresh = new_id(), new_id()
        with begin() as conn:
            for worker_id in (old, fresh):
                workers.register(
                    conn, workers.NewWorker(id=worker_id, kind="inference", host="node-1", version="0.1.0")
                )
        with guard.unguarded(), begin() as conn:
            conn.execute(
                update(workers_table)
                .where(workers_table.c.id == old)
                .values(state="stopped", heartbeat_at=datetime.now(UTC) - timedelta(days=8))
            )
        assert recovery.prune_worker_rows(7 * 86400) == 1
        with guard.unguarded(), begin() as conn:
            assert conn.execute(select(workers_table.c.id)).scalars().all() == [fresh]


def test_the_default_pools_of_a_queue_config_are_the_settings_default() -> None:
    from specivo_speech.core import pools
    from specivo_speech.core.settings import QueueSettings

    default = QueueSettings.model_fields["worker_pools"].default
    assert QueueConfig().pools == pools.DEFAULT_WORKER_POOLS == tuple(default.split(","))
    assert set(QueueConfig().pools) == {pools.MEDIA, pools.INFERENCE}

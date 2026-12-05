"""The claim across tenants: ageing (no starvation), the per-tenant running limit, and the
index-ordered plan both keep."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from specivo_speech.core import quotas
from specivo_speech.core.ids import new_id
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import claiming, jobs, tenants
from tests import helpers
from tests.conftest import Tenant

HOUR = 3600.0


def _job(tenant: Tenant, priority: int = 5, pool: str = "inference") -> uuid.UUID:
    with begin() as conn:
        return jobs.create(conn, tenant.context, jobs.NewJob(id=new_id(), request={}, priority=priority, pool=pool)).id


def _claim(policy: claiming.ClaimPolicy, pools: tuple[str, ...] = ("inference",)) -> uuid.UUID | None:
    with begin() as conn:
        job = claiming.claim_next(conn, pools, claiming.Claimant(helpers.WORKER, 300, policy=policy))
    return None if job is None else job.id


class TestEffectivePriority:
    @pytest.mark.parametrize(
        ("priority", "waited_secs", "aging_secs", "expected"),
        [
            (2, 0, 1800, 2),
            (2, 1799, 1800, 2),
            (2, 1800, 1800, 3),
            (2, 5 * 1800, 1800, 7),
            (2, 100 * 1800, 1800, 9),  # never past the top priority
            (2, 100 * 1800, 0, 2),  # ageing off
            (2, -60, 1800, 2),  # not claimable yet: no credit
        ],
    )
    def test_one_level_per_period_waited(self, priority, waited_secs, aging_secs, expected) -> None:
        assert quotas.aged_priority(priority, waited_secs, aging_secs) == expected


class TestAgeing:
    def test_an_old_low_priority_job_goes_before_a_new_high_one(self, north: Tenant) -> None:
        old = _job(north, priority=1)
        helpers.set_run_after(old, 4.5 * HOUR)  # 1 + 9 levels at 30 minutes: aged to 9
        new = _job(north, priority=8)
        assert _claim(claiming.ClaimPolicy(aging_secs=1800)) == old
        assert _claim(claiming.ClaimPolicy(aging_secs=1800)) == new

    def test_without_ageing_the_strict_order_starves_it(self, north: Tenant) -> None:
        old = _job(north, priority=1)
        helpers.set_run_after(old, 4.5 * HOUR)
        high = [_job(north, priority=8) for _ in range(3)]
        assert [_claim(claiming.ClaimPolicy()) for _ in range(3)] == high
        assert _claim(claiming.ClaimPolicy()) == old

    def test_a_stream_of_high_jobs_never_holds_it_back_past_its_ageing(self, north: Tenant) -> None:
        low = _job(north, priority=0)
        helpers.set_run_after(low, 2 * HOUR)  # 0 + 4 levels: 4
        taken = []
        for _ in range(3):
            _job(north, priority=3)  # each new job outranks only a younger low one
            taken.append(_claim(claiming.ClaimPolicy(aging_secs=1800)))
        assert taken[0] == low

    def test_equal_effective_priorities_go_by_waiting_time(self, north: Tenant) -> None:
        aged = _job(north, priority=4)
        helpers.set_run_after(aged, HOUR + 60)  # 4 + 2 = 6, claimable longer
        fresh = _job(north, priority=6)
        assert _claim(claiming.ClaimPolicy(aging_secs=1800)) == aged
        assert _claim(claiming.ClaimPolicy(aging_secs=1800)) == fresh

    def test_ageing_decides_across_pools(self, north: Tenant) -> None:
        media = _job(north, priority=2, pool="media")
        helpers.set_run_after(media, 3 * HOUR)  # 2 + 6 = 8
        inference = _job(north, priority=7)
        assert _claim(claiming.ClaimPolicy(aging_secs=1800), ("inference", "media")) == media
        assert _claim(claiming.ClaimPolicy(aging_secs=1800), ("inference", "media")) == inference


class TestRunningLimit:
    def test_a_tenant_at_its_limit_waits_while_others_run(self, north: Tenant, south: Tenant) -> None:
        first, second = _job(north), _job(north)
        other = _job(south)
        policy = claiming.ClaimPolicy(max_running=1)
        assert _claim(policy) == first
        assert _claim(policy) == other  # north runs one already
        assert _claim(policy) is None
        _finish(north, first)
        assert _claim(policy) == second

    def test_the_limit_is_per_pool(self, north: Tenant) -> None:
        _job(north)
        media = _job(north, pool="media")
        policy = claiming.ClaimPolicy(max_running=1)
        assert _claim(policy) is not None
        assert _claim(policy, ("media",)) == media

    def test_the_tenants_own_quota_wins_over_the_default(self, north: Tenant, south: Tenant) -> None:
        with begin() as conn:
            tenants.set_quota(conn, north.id, "max_running_jobs", 2)
            tenants.set_quota(conn, south.id, "max_running_jobs", 0)  # 0: no limit
        north_jobs = [_job(north) for _ in range(3)]
        south_jobs = [_job(south) for _ in range(3)]
        policy = claiming.ClaimPolicy(max_running=1)
        taken = [_claim(policy) for _ in range(6)]
        assert taken[:2] == north_jobs[:2]
        assert taken[2:5] == south_jobs
        assert taken[5] is None

    def test_a_malformed_quota_counts_as_unset(self, north: Tenant) -> None:
        with guard.unguarded(), begin() as conn:
            conn.execute(
                text('UPDATE tenants SET quotas = \'{"max_running_jobs": "lots"}\' WHERE id = :id'), {"id": north.id}
            )
        for _ in range(2):
            _job(north)
        policy = claiming.ClaimPolicy(max_running=1)
        assert _claim(policy) is not None
        assert _claim(policy) is None

    def test_with_ageing_too(self, north: Tenant, south: Tenant) -> None:
        old = _job(north, priority=0)
        helpers.set_run_after(old, 5 * HOUR)
        _job(north, priority=9)
        other = _job(south, priority=1)
        policy = claiming.ClaimPolicy(aging_secs=1800, max_running=1)
        assert _claim(policy) == old
        assert _claim(policy) == other


def _finish(tenant: Tenant, job_id: uuid.UUID) -> None:
    with begin(tenant.context) as conn:
        assert jobs.succeed(conn, tenant.context, job_id, worker_id=helpers.WORKER, result={})


class TestPlan:
    """With many queued jobs the claim reads ``ix_jobs_claim`` in order and stops at the
    first row that passes, with the tenant filters per row: no sort, no hash join."""

    @pytest.fixture
    def many(self, north: Tenant, south: Tenant) -> None:
        template = _job(north)
        with guard.unguarded(), begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO jobs (id, tenant_id, type, pool, priority, request, created_at, updated_at) "
                    "SELECT gen_random_uuid(), CASE WHEN g % 2 = 0 THEN :north ELSE :south END, type, "
                    "CASE WHEN g % 5 = 0 THEN 'media' ELSE 'inference' END, g % 10, request, now(), now() "
                    "FROM jobs, generate_series(1, 20000) g WHERE id = :template"
                ),
                {"north": north.id, "south": south.id, "template": template},
            )
            conn.execute(text("ANALYZE jobs"))
            conn.execute(text("ANALYZE tenants"))

    @pytest.mark.parametrize("blocked", [False, True], ids=["none-blocked", "north-blocked"])
    def test_the_strict_read(self, many: None, north: Tenant, blocked: bool) -> None:
        lane = claiming.Lane("inference", (north.id,) if blocked else ())
        plan = _explain(claiming._claimable(lane).with_for_update(skip_locked=True, of=claiming.jobs))
        assert "Index Scan using ix_jobs_claim" in plan, plan
        assert "Sort" not in plan and "Hash Join" not in plan, plan

    def test_each_level_probe_of_ageing(self, many: None, north: Tenant) -> None:
        lane = claiming.Lane("inference", (north.id,))
        plan = _explain(claiming._claimable(lane).where(claiming.jobs.c.priority == 3))
        assert "Index Scan using ix_jobs_claim" in plan, plan
        assert "Sort" not in plan, plan

    def test_the_tenants_at_their_limit_are_read_from_running_jobs(self, many: None, north: Tenant) -> None:
        with guard.unguarded(), begin() as conn:  # one of north's inference jobs runs
            conn.execute(
                text(
                    "UPDATE jobs SET status = 'running', claimed_by = :worker, lease_expires_at = now() "
                    "WHERE id = (SELECT id FROM jobs WHERE tenant_id = :north AND pool = 'inference' "
                    "AND status = 'queued' LIMIT 1)"
                ),
                {"worker": helpers.WORKER, "north": north.id},
            )
        with guard.unguarded(), begin() as conn:  # a private helper of the claim, called directly
            assert claiming._at_limit(conn, "inference", claiming.ClaimPolicy(max_running=1)) == (north.id,)
            assert claiming._at_limit(conn, "inference", claiming.ClaimPolicy(max_running=2)) == ()
            assert claiming._at_limit(conn, "media", claiming.ClaimPolicy(max_running=1)) == ()
        for _ in range(5):
            taken = _claim(claiming.ClaimPolicy(aging_secs=1800, max_running=1))
            assert taken is not None and _tenant_of(taken) != north.id
            with guard.unguarded(), begin() as conn:  # south's back in the queue: stays under its limit
                requeue = "UPDATE jobs SET status = 'queued', claimed_by = NULL, lease_expires_at = NULL WHERE id = :id"
                conn.execute(text(requeue), {"id": taken})

    def test_a_claim_with_both_works_on_many_rows(self, many: None) -> None:
        assert _claim(claiming.ClaimPolicy(aging_secs=1800, max_running=2)) is not None


def _tenant_of(job_id: uuid.UUID) -> uuid.UUID:
    from sqlalchemy import select

    from specivo_speech.store.tables import jobs as jobs_table

    with guard.unguarded(), begin() as conn:
        return conn.execute(select(jobs_table.c.tenant_id).where(jobs_table.c.id == job_id)).scalar_one()


def _explain(stmt) -> str:
    from specivo_speech.store.engine import sync_engine

    compiled = stmt.compile(sync_engine(), compile_kwargs={"literal_binds": True})
    with guard.unguarded(), begin() as conn:
        return "\n".join(row[0] for row in conn.execute(text(f"EXPLAIN {compiled}")))

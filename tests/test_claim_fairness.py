"""The claim across tenants: ageing (no starvation), the per-tenant running limit, and the
index-ordered plan both keep."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text, update

from specivo_speech.core import quotas
from specivo_speech.core.ids import new_id
from specivo_speech.queue import claims
from specivo_speech.queue.config import QueueConfig
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import claiming, jobs, tenants
from specivo_speech.store.tables import tenants as tenants_table
from tests import helpers
from tests.conftest import Tenant, make_tenant

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

HOUR = 3600.0


def _job(tenant: Tenant, priority: int = 5, pool: str = "inference") -> uuid.UUID:
    with begin() as conn:
        return jobs.create(
            conn, tenant.context, jobs.NewJob(id=new_id(), request={}, priority=priority, pool=pool, trace_parent=None)
        ).id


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
            stmt = update(tenants_table).where(tenants_table.c.id == north.id)
            conn.execute(stmt.values(quotas={"max_running_jobs": "lots"}))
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


class TestTenantTurns:
    """One media worker, one job at a time: a tenant that queued many conversions must not
    keep another tenant's media work (a conversion, or a transcription's prepare) behind
    all of them. The running limit and ageing alone do not prevent it (the first test)."""

    def test_without_turns_one_tenants_queue_holds_back_another_tenant(self, north: Tenant, south: Tenant) -> None:
        conversions = [_job(north, pool="media") for _ in range(5)]
        prepare = _job(south, pool="media")  # a transcription's prepare, queued just after
        policy = claiming.ClaimPolicy(aging_secs=1800, max_running=1)  # ageing and a running limit of 1
        taken = []
        for _ in range(6):
            job_id = _claim(policy, ("media",))
            assert job_id is not None
            taken.append(job_id)
            _finish(_owner(job_id, north, south), job_id)  # one job at a time: nothing runs at the next claim
        assert taken == [*conversions, prepare]  # it waited for all five

    def test_with_turns_the_other_tenant_goes_next(self, north: Tenant, south: Tenant) -> None:
        conversions = [_job(north, pool="media") for _ in range(5)]
        prepare = _job(south, pool="media")
        taken = _run_one_at_a_time(6, north, south)
        assert taken[:3] == [conversions[0], prepare, conversions[1]]
        assert taken[3:] == conversions[2:]  # alone in the queue: north goes on without waiting

    def test_three_tenants_take_turns(self, north: Tenant, south: Tenant) -> None:
        east = make_tenant("east")
        mine = {t.id: [_job(t, pool="media") for _ in range(3)] for t in (north, south, east)}
        taken = _run_one_at_a_time(9, north, south, east)
        owners = [next(tid for tid, ids in mine.items() if job in ids) for job in taken]
        assert owners == [north.id, south.id, east.id] * 3

    def test_a_higher_priority_still_goes_first(self, north: Tenant, south: Tenant) -> None:
        urgent = [_job(north, priority=7, pool="media") for _ in range(2)]
        other = _job(south, priority=5, pool="media")
        assert _run_one_at_a_time(3, north, south) == [*urgent, other]

    def test_a_job_aged_past_the_others_goes_first_though_its_tenant_was_just_served(
        self, north: Tenant, south: Tenant
    ) -> None:
        """Ageing decides before turns: effective priority 7 against 5."""
        first = _job(north, priority=9, pool="media")
        old = _job(north, priority=5, pool="media")
        helpers.set_run_after(old, HOUR + 60)  # 5 + 2 = 7
        other = _job(south, priority=5, pool="media")
        assert _run_one_at_a_time(3, north, south) == [first, old, other]

    def test_equal_by_ageing_the_tenants_alternate(self, north: Tenant, south: Tenant) -> None:
        mine = [_job(north, priority=4, pool="media") for _ in range(3)]
        for job in mine:
            helpers.set_run_after(job, HOUR + 300)  # 4 + 2 = 6, and waiting the longest
        theirs = [_job(south, priority=5, pool="media") for _ in range(2)]
        for job in theirs:
            helpers.set_run_after(job, 1860)  # 5 + 1 = 6
        assert _run_one_at_a_time(5, north, south) == [mine[0], theirs[0], mine[1], theirs[1], mine[2]]

    def test_turns_are_only_for_the_media_pool(self, north: Tenant, south: Tenant) -> None:
        mine = [_job(north) for _ in range(2)]
        other = _job(south)
        assert _run_one_at_a_time(3, north, south, pools=("inference",)) == [*mine, other]

    def test_turns_off_keeps_the_queue_order(self, north: Tenant, south: Tenant) -> None:
        mine = [_job(north, pool="media") for _ in range(2)]
        other = _job(south, pool="media")
        assert _run_one_at_a_time(3, north, south, size=0) == [*mine, other]

    def test_the_memory_keeps_the_last_tenants_most_recent_last(self) -> None:
        turns = claims.TenantTurns(2)
        a, b, c = (uuid.uuid4() for _ in range(3))
        for tenant in (a, b, a, c):
            turns.served("media", tenant)
        turns.served("inference", b)  # not a pool with turns
        assert turns.recent == {"media": (a, c)}


def _owner(job_id: uuid.UUID, *tenants: Tenant) -> Tenant:
    owner = _tenant_of(job_id)
    return next(t for t in tenants if t.id == owner)


def _run_one_at_a_time(
    count: int, *tenants: Tenant, pools: tuple[str, ...] = ("media",), size: int = 8
) -> list[uuid.UUID]:
    """One worker that claims a job, finishes it, and claims the next, as a media daemon does."""
    config = QueueConfig(pools=pools, aging_secs=1800, tenant_turns=size)
    turns = claims.TenantTurns(size)
    taken = []
    for _ in range(count):
        job = claims.claim(helpers.WORKER, config, turns=turns)
        assert job is not None
        taken.append(job.id)
        _finish(_owner(job.id, *tenants), job.id)
    return taken


@pytest.mark.pg_only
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

    @pytest.mark.parametrize("blocked", [0, 1, 8], ids=["none-blocked", "north-blocked", "turns-blocked"])
    def test_the_strict_read(self, many: None, north: Tenant, blocked: int) -> None:
        # turns-blocked: the read of tenant turns, with the recently served tenants excluded
        others = tuple(uuid.uuid4() for _ in range(max(0, blocked - 1)))
        lane = claiming.Lane("inference", (north.id, *others) if blocked else ())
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

    def test_a_claim_with_turns_works_on_many_rows(self, many: None, north: Tenant, south: Tenant) -> None:
        turns = claiming.Turns({"media": (south.id, north.id)})
        claimant = claiming.Claimant(helpers.WORKER, 300, policy=claiming.ClaimPolicy(aging_secs=1800), turns=turns)
        with begin() as conn:
            job = claiming.claim_next(conn, ("media",), claimant)
        assert job is not None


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

"""Parking: the queued jobs of a suspended tenant, out of the claim's way. Added in 0.4.0.

``tenants.set_status`` parks a tenant's queued jobs when it suspends the tenant and returns
them when it activates it. A parked job stays ``queued`` with its priority, ``run_after``
and id as they were, so it comes back with its earlier backoff and place in the order;
only ``parked_at`` is set, which takes it out of ``ix_jobs_claim``: however many jobs a
suspended tenant has, a claim reads none of them.

Both run with the tenant's row locked. A submit or a retry locks that row first
(``api.v1.services.admission``), so it is either committed before the suspension and parked
with the rest, or it sees the suspended tenant and is refused. A worker takes no such
lock: a job it gives back while the tenant is being suspended (a hand-back, a hand-over, a
failed attempt, a recovered lease) may stay unparked. The claim checks the tenant's status
per row as well, so such a job waits too; it is at most what the tenant had running.
Nothing but this module sets ``parked_at``, so no job can be parked after an activation has
passed and stay behind.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Connection, literal_column, update

from specivo_speech.store.notify import wake
from specivo_speech.store.scope import cross_tenant
from specivo_speech.store.tables import jobs
from specivo_speech.store.types import utcnow

# A literal, as in ``repos.jobs``: it matches the partial indexes' predicates.
_QUEUED = literal_column("'queued'")


@cross_tenant
def park(conn: Connection, tenant_id: uuid.UUID) -> int:
    """Park the tenant's queued jobs; how many. A job a worker claims at this moment is
    running by the time its row is free, and is left alone."""
    mine = (jobs.c.tenant_id == tenant_id, jobs.c.status == _QUEUED, jobs.c.parked_at.is_(None))
    return conn.execute(update(jobs).where(*mine).values(parked_at=utcnow())).rowcount


@cross_tenant
def unpark(conn: Connection, tenant_id: uuid.UUID) -> int:
    """Return the tenant's parked jobs to the queue and wake their pools; how many."""
    mine = (jobs.c.tenant_id == tenant_id, jobs.c.status == _QUEUED, jobs.c.parked_at.is_not(None))
    pools = conn.execute(update(jobs).where(*mine).values(parked_at=None).returning(jobs.c.pool)).scalars().all()
    for pool in sorted(set(pools)):
        wake(conn, pool)
    return len(pools)

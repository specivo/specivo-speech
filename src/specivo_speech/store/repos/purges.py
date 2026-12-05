"""A tenant purge: every row of one tenant, in the order the foreign keys need. Added in 0.2.0.

The housekeeper runs it for a tenant marked ``deleting`` (``specivo-speech tenants
purge``): first ``stop_jobs`` until none runs, then the blobs, then ``delete_data``,
then the purge's receipt (``deletions.record_purge``) and the tombstone
(``tenants.mark_deleted``). Kept for the tenant: its scrubbed ``tenants`` row, its
``usage_records`` (no content: counts and durations, for billing) and the purge's
receipt.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Connection, Table, delete, func, select, update

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import (
    api_keys,
    deletion_receipts,
    files,
    idempotency_keys,
    job_events,
    jobs,
    outbox_events,
    transcripts,
    webhook_deliveries,
    webhook_endpoints,
)
from specivo_speech.store.types import utc_after, utcnow

# Children before parents.
_ORDER: tuple[Table, ...] = (
    webhook_deliveries,
    webhook_endpoints,
    outbox_events,
    idempotency_keys,
    deletion_receipts,
    transcripts,
    job_events,
    jobs,
    files,
    api_keys,
)


@tenant_scoped
def stop_jobs(conn: Connection, tenant: TenantContext) -> int:
    """Cancel the tenant's queued jobs and ask its running ones to stop; returns how
    many still run (the purge waits for them)."""
    mine = jobs.c.tenant_id == tenant.tenant_id
    conn.execute(
        update(jobs)
        .where(mine, jobs.c.status == "queued")
        .values(
            status="cancelled",
            stage=None,
            finished_at=utcnow(),
            expires_at=utc_after(jobs.c.retain_secs),
            updated_at=utcnow(),
        )
    )
    conn.execute(
        update(jobs).where(mine, jobs.c.status == "running").values(cancel_requested=True, updated_at=utcnow())
    )
    return conn.execute(select(func.count()).select_from(jobs).where(mine, jobs.c.status == "running")).scalar_one()


@tenant_scoped
def delete_data(conn: Connection, tenant: TenantContext) -> dict[str, int]:
    """Delete every row of the tenant but its usage records; returns the rows deleted
    by table."""
    # A file's copies refer to it (RESTRICT): undo the references first.
    conn.execute(
        update(files)
        .where(files.c.tenant_id == tenant.tenant_id, files.c.derived_from_id.is_not(None))
        .values(derived_from_id=None)
    )
    counts: dict[str, int] = {}
    for table in _ORDER:
        column: Any = table.c.tenant_id
        counts[table.name] = conn.execute(delete(table).where(column == tenant.tenant_id)).rowcount
    return counts

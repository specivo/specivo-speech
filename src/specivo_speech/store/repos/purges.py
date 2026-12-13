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
    recognize_calls,
    transcripts,
    url_fetches,
    vendor_credentials,
    webhook_deliveries,
    webhook_endpoints,
    webhook_send_buckets,
)
from specivo_speech.store.types import utc_after, utcnow

# Children before parents; the bucket first, as a webhook send takes it before its delivery.
_ORDER: tuple[Table, ...] = (
    webhook_send_buckets,
    webhook_deliveries,
    webhook_endpoints,
    outbox_events,
    idempotency_keys,
    deletion_receipts,
    transcripts,
    job_events,
    jobs,
    url_fetches,
    files,
    recognize_calls,
    api_keys,
    vendor_credentials,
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
def has_data(conn: Connection, tenant: TenantContext) -> bool:
    """Whether any row of the tenant is left that a purge deletes (its own purge
    receipts aside)."""
    for table in _ORDER:
        column: Any = table.c.tenant_id
        stmt = select(column).where(column == tenant.tenant_id)
        if table is deletion_receipts:
            stmt = stmt.where(deletion_receipts.c.cause != "purge")
        if conn.execute(stmt.limit(1)).first() is not None:
            return True
    return False


@tenant_scoped
def delete_data(conn: Connection, tenant: TenantContext) -> dict[str, int]:
    """Delete every row of the tenant but its usage records and its purge receipts;
    returns the rows deleted by table."""
    # A file's copies refer to it (RESTRICT): undo the references first.
    conn.execute(
        update(files)
        .where(files.c.tenant_id == tenant.tenant_id, files.c.derived_from_id.is_not(None))
        .values(derived_from_id=None)
    )
    counts: dict[str, int] = {}
    for table in _ORDER:
        column: Any = table.c.tenant_id
        stmt = delete(table).where(column == tenant.tenant_id)
        if table is deletion_receipts:
            stmt = stmt.where(deletion_receipts.c.cause != "purge")
        counts[table.name] = conn.execute(stmt).rowcount
    return counts

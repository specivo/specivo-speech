"""Tenant purges: every row and every blob of a tenant marked ``deleting``.

``specivo-speech tenants purge NAME`` marks the tenant ``deleting``: its keys stop
working at once and its queued jobs are no longer claimed. The housekeeper's retention
sweep then purges it, step by step, each step safe to repeat (a purge cut off by a
restart, or run by two housekeepers at once, picks up where it stopped):

1. queued jobs are cancelled and running ones asked to stop; while any still runs, the
   purge waits for the next run;
2. every blob under the tenant's prefix is deleted;
3. every row of the tenant in the order the foreign keys need
   (``store.repos.purges``), with one receipt of cause ``purge`` (the counts), and the tenant row becomes a
   scrubbed tombstone (``status = deleted``; its name is free again), all in the same
   transaction, under the tenant row's lock;
4. the blobs again (anything stored while step 3 ran).

A request that was already past its key check when the purge began (a long upload) may
still write a row after step 3: its insert waits for the tenant row's lock and then
succeeds against the tombstone. So each sweep looks at a purged tenant again and, if
anything is left, deletes the blobs and the rows once more, with another ``purge``
receipt, until one such check has run ``LEFTOVER_SECS`` or more after the purge (then
``tenants.purge_settled``): a housekeeper that was down meanwhile still makes that check.

Kept: the tenant's ``usage_records`` (counts and durations, no content; until the sweep's
``RETENTION_USAGE_MONTHS`` window), the purge receipt (until ``RETENTION_RECEIPT_DAYS``) and
its audit rows, whose client addresses are cleared in step 3 and by each later look.

Versioned S3 buckets keep a noncurrent version of every deleted object: use an
unversioned bucket, or a lifecycle rule that expires noncurrent versions (and aborts
incomplete multipart uploads), or the purge leaves the content behind in the bucket.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial

from sqlalchemy import Connection

from specivo_speech.blob.base import BlobStore
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import audit, clock, deletions, purges, tenants

log = logging.getLogger("housekeeper.purge")

# A purged tenant is checked for rows of requests that were in flight until a check ran
# this long after the purge (longer than any request may last).
LEFTOVER_SECS = 24 * 3600


@dataclass
class PurgeResult:
    tenant_id: uuid.UUID
    done: bool = False
    leftover: bool = False  # a check after the purge, not the purge itself
    failed: bool = False
    running_jobs: int = 0
    blobs: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    addresses: int = 0  # audit rows whose client address was cleared


def _audit(conn: Connection, tenant_id: uuid.UUID, receipt_id: uuid.UUID, result: PurgeResult) -> None:
    entry = audit.AuditEntry(
        audit.Action.TENANT_PURGED,
        "system",
        tenant_id=tenant_id,
        target_kind="tenant",
        target_id=str(tenant_id),
        details={
            "receipt_id": receipt_id,
            "counts": result.counts,
            "blobs": result.blobs,
            "addresses": result.addresses,
        },
    )
    audit.record(conn, entry)


def purge_tenant(store: BlobStore, tenant_id: uuid.UUID) -> PurgeResult:
    """Purge one tenant marked ``deleting``; ``done`` False while its jobs still run."""
    tenant = TenantContext(tenant_id)
    result = PurgeResult(tenant_id)
    with begin(tenant) as conn:
        result.running_jobs = purges.stop_jobs(conn, tenant)
    if result.running_jobs:
        log.info("Purge of tenant %s waits for %d running jobs", tenant_id, result.running_jobs)
        return result
    blobs = store.for_tenant(tenant)
    result.blobs = blobs.delete_all()
    with begin(tenant) as conn:
        # One transaction, under the tenant row's lock: the rows, the receipt and the
        # tombstone together, once (a second housekeeper finds it done).
        if not tenants.lock_deleting(conn, tenant_id):
            return result
        result.counts = purges.delete_data(conn, tenant)
        receipt_id = deletions.record_purge(conn, tenant, result.counts, result.blobs)
        result.addresses = audit.clear_addresses(conn, tenant)
        tenants.mark_deleted(conn, tenant_id)
        _audit(conn, tenant_id, receipt_id, result)
    late = blobs.delete_all()  # anything stored while the rows went
    if late:
        log.info("Purge of tenant %s: %d more blobs removed after the rows", tenant_id, late)
    result.done = True
    log.info("Purged tenant %s: %d blobs, rows %s", tenant_id, result.blobs, result.counts)
    return result


def purge_leftovers(store: BlobStore, purged: tenants.Purged) -> PurgeResult:
    """Delete what a request in flight wrote after the tenant was purged (nothing when
    nothing is left); settle the tenant once a check ran ``LEFTOVER_SECS`` after it."""
    tenant_id = purged.id
    tenant = TenantContext(tenant_id)
    result = PurgeResult(tenant_id, leftover=True)
    with begin(tenant) as conn:
        checked_at = clock.now(conn)  # the clock ``purged_at`` was set by
        left = purges.has_data(conn, tenant)
        result.addresses = audit.clear_addresses(conn, tenant)
    blobs = store.for_tenant(tenant)
    result.blobs = blobs.delete_all()
    if left:
        with begin(tenant) as conn:
            if not tenants.lock_deleted(conn, tenant_id):
                return result
            purges.stop_jobs(conn, tenant)  # the tenant is not active: none runs
            result.counts = purges.delete_data(conn, tenant)
            receipt_id = deletions.record_purge(conn, tenant, result.counts, result.blobs)
            _audit(conn, tenant_id, receipt_id, result)
        result.blobs += blobs.delete_all()
        log.warning("Purged tenant %s again: rows written after its purge %s", tenant_id, result.counts)
    result.done = bool(left or result.blobs)
    if checked_at - purged.purged_at >= timedelta(seconds=LEFTOVER_SECS):
        with begin() as conn:
            tenants.settle(conn, tenant_id)
    return result


def purge_pending(store: BlobStore, spent: Callable[[], bool] = lambda: False) -> list[PurgeResult]:
    """Purge every tenant marked ``deleting``, then look again at those purged lately;
    one failing does not stop the others. Stops between tenants once ``spent()``."""
    with begin() as conn:
        pending: list[tuple[uuid.UUID, Callable[[], PurgeResult]]] = [
            (t, partial(purge_tenant, store, t)) for t in tenants.deleting(conn)
        ]
        pending += [(p.id, partial(purge_leftovers, store, p)) for p in tenants.unsettled(conn)]
    results = []
    for tenant_id, work in pending:
        if spent():
            break
        try:
            results.append(work())
        except Exception as exc:
            results.append(PurgeResult(tenant_id, failed=True))
            log.warning("Purge of tenant %s failed (retried next run): %s", tenant_id, safe_error(exc))
    return results

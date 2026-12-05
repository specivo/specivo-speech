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

Kept: the tenant's ``usage_records`` (counts and durations, no content) and the purge
receipt (until ``RETENTION_RECEIPT_DAYS``).

Versioned S3 buckets keep a noncurrent version of every deleted object: use an
unversioned bucket, or a lifecycle rule that expires noncurrent versions (and aborts
incomplete multipart uploads), or the purge leaves the content behind in the bucket.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field

from specivo_speech.blob.base import BlobStore
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import deletions, purges, tenants

log = logging.getLogger("housekeeper.purge")


@dataclass
class PurgeResult:
    tenant_id: uuid.UUID
    done: bool = False
    running_jobs: int = 0
    blobs: int = 0
    counts: dict[str, int] = field(default_factory=dict)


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
        deletions.record_purge(conn, tenant, result.counts, result.blobs)
        tenants.mark_deleted(conn, tenant_id)
    late = blobs.delete_all()  # anything stored while the rows went
    if late:
        log.info("Purge of tenant %s: %d more blobs removed after the rows", tenant_id, late)
    result.done = True
    log.info("Purged tenant %s: %d blobs, rows %s", tenant_id, result.blobs, result.counts)
    return result


def purge_pending(store: BlobStore) -> list[PurgeResult]:
    """Purge every tenant marked ``deleting`` (one failing does not stop the others)."""
    with begin() as conn:
        pending = tenants.deleting(conn)
    results = []
    for tenant_id in pending:
        try:
            results.append(purge_tenant(store, tenant_id))
        except Exception as exc:
            log.warning("Purge of tenant %s failed (retried next run): %s", tenant_id, str(exc).strip()[:200])
    return results

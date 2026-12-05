"""Deletion receipts: read one. Added in 0.2.0."""

from __future__ import annotations

import uuid
from datetime import timedelta

from specivo_speech.api.v1.errors import not_found
from specivo_speech.api.v1.schemas.edits import DeletionReceipt
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import deletions
from specivo_speech.store.rows import DeletionReceiptRow


def render(row: DeletionReceiptRow, keep_days: int | None = None) -> DeletionReceipt:
    """``keep_days``: how long the deployment keeps receipts (None: until deleted)."""
    return DeletionReceipt(
        id=row.id,
        cause=row.cause,
        file_ids=[uuid.UUID(str(f)) for f in row.file_ids],
        key_id=row.key_id,
        job_id=row.job_id,
        blobs=row.blobs,
        blobs_removed=row.blobs_removed,
        deleted_at=row.created_at,
        completed_at=row.completed_at,
        transcript_ids=[uuid.UUID(str(t)) for t in row.transcript_ids],
        job_ids=[uuid.UUID(str(j)) for j in row.job_ids],
        counts=row.counts,
        expires_at=row.created_at + timedelta(days=keep_days) if keep_days else None,
    )


async def get(tenant: TenantContext, receipt_id: uuid.UUID, keep_days: int | None = None) -> DeletionReceipt:
    async with abegin(tenant) as conn:
        row = await conn.run_sync(deletions.get, tenant, receipt_id)
    if row is None:
        raise not_found("deletion receipt")
    return render(row, keep_days)

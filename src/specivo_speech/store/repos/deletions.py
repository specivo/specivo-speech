"""Deleting files, and the receipts that say what was deleted. Added in 0.2.0.

One way for every deletion of a file's content: ``DELETE /v1/files/{id}``, an edit's
``delete_source``, a job's source retention (``delete_on_success``), and
``DELETE /v1/jobs/{id}`` for a job's outputs. ``delete_files`` (in the caller's
transaction):

1. locks the files ``FOR UPDATE`` (a job being created from one holds it ``FOR
   SHARE``, so the check below sees that job), with every live file that holds the
   same audio and goes with them (``files.cascade``: recognition audio and
   conversions, and theirs; an edit's output holds other audio and stays). A job's
   source retention takes only recognition audio along: the conversions a client
   made of the source are its own;
2. refuses with ``FileInUse`` while a queued or running job reads any of them (the job
   that asks excepted: an edit deleting its own source);
3. marks them deleted (tombstones without name, client reference, metadata or
   checksum, ``files.mark_deleted``);
4. writes a receipt: the cause, who asked (key, job), the file ids (the ones asked for
   first), the number of blobs to remove, and the time.

The caller commits, removes the blobs and then records how many went (``complete``):
the API before it answers, a worker right after its finishing transaction. A blob
that could not be removed belongs to no live file, so
the blob sweep removes it after ``BLOB_ORPHAN_GRACE_SECS``; its receipt then shows
fewer ``blobs_removed`` than ``blobs``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import Connection, insert, select, update

from specivo_speech.core.errors import FileInUse
from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import files, jobs
from specivo_speech.store.repos._rows import changed, identity, one_or_none
from specivo_speech.store.rows import DeletionReceiptRow, FileRow
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import deletion_receipts
from specivo_speech.store.types import utcnow


@dataclass(frozen=True)
class Asked:
    """Why and for whom: ``cause`` (``api``, ``delete_source``, ``retention``,
    ``job_delete``), the key that asked, the job that did it."""

    cause: str
    key_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Deletion:
    """What a deletion marked: the receipt (None when nothing was live), the files, and
    the blob keys the caller removes."""

    receipt_id: uuid.UUID | None
    file_ids: list[uuid.UUID]
    keys: list[str]


_NOTHING = Deletion(None, [], [])


def _live(conn: Connection, tenant: TenantContext, file_ids: Sequence[uuid.UUID]) -> list[FileRow]:
    found = [files.get(conn, tenant, file_id, lock="update") for file_id in file_ids]
    return [f for f in found if f is not None and f.status != "deleted"]


@tenant_scoped
def delete_files(
    conn: Connection,
    tenant: TenantContext,
    file_ids: Sequence[uuid.UUID],
    asked: Asked,
) -> Deletion:
    """Delete these files and what goes with them, as the module docstring says. Files
    that are missing or deleted already are skipped; nothing live: no receipt."""
    roots = _live(conn, tenant, file_ids)
    if not roots:
        return _NOTHING
    roles = files.RECOGNITION_ONLY if asked.cause == "retention" else files.SAME_AUDIO_ROLES
    going = [*roots, *files.cascade(conn, tenant, [f.id for f in roots], roles)]
    for file in going:
        if jobs.reads_file(conn, tenant, file.id, except_job=asked.job_id):
            raise FileInUse(str(file.id))
    for file in going:
        files.mark_deleted(conn, tenant, file.id)
    keys = [f.blob_key for f in going if f.blob_key]
    receipt_id = new_id()
    conn.execute(
        insert(deletion_receipts).values(
            **identity(receipt_id),
            tenant_id=tenant.tenant_id,
            cause=asked.cause,
            key_id=asked.key_id,
            job_id=asked.job_id,
            file_ids=[str(f.id) for f in going],
            blobs=len(keys),
        )
    )
    return Deletion(receipt_id, [f.id for f in going], keys)


@tenant_scoped
def complete(conn: Connection, tenant: TenantContext, receipt_id: uuid.UUID, removed: int) -> bool:
    """Record how many of the receipt's blobs were removed, and when."""
    stmt = (
        update(deletion_receipts)
        .where(deletion_receipts.c.tenant_id == tenant.tenant_id, deletion_receipts.c.id == receipt_id)
        .values(blobs_removed=removed, completed_at=utcnow())
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def get(conn: Connection, tenant: TenantContext, receipt_id: uuid.UUID) -> DeletionReceiptRow | None:
    stmt = select(deletion_receipts).where(
        deletion_receipts.c.tenant_id == tenant.tenant_id, deletion_receipts.c.id == receipt_id
    )
    return one_or_none(conn, stmt, DeletionReceiptRow)

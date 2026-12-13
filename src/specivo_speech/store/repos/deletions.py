"""Deletions, and the receipts that say what was deleted. Added in 0.2.0.

The receipt is the audit row of a deletion: every deletion of stored content or of a
record writes one, with its cause (``DELETION_CAUSES``), who asked (key, job), the ids,
and how many blobs went. Receipts are kept ``RETENTION_RECEIPT_DAYS`` from when they
were written (``expire``, the housekeeper); a tenant purge deletes the tenant's
receipts and writes one ``purge`` receipt with counts in their place.

One way for every deletion of a file's content: ``DELETE /v1/files/{id}``, an edit's
``delete_source``, a job's source retention (``delete_on_success``),
``DELETE /v1/jobs/{id}`` for a job's outputs, and the housekeeper's expiry (cause
``expiry``, which takes only recognition audio along: every other file expires on its
own). ``delete_files`` (in the caller's transaction):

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

A file's transcripts stay when it is deleted, but for the one an edit with ``delete_source``
re-timed (added in 0.4.0): it goes with the file, on its receipt.

Transcripts (``delete_transcripts``: ``DELETE /v1/transcripts/{id}``, ``DELETE /v1/jobs/{id}``
of their job, and expiry) become tombstones the same way (the job's deletion then removes the
row too); expired job records are deleted by ``expiry.delete_expired_jobs`` and
recorded with ``record_jobs``.

Every deleted file (but recognition audio, which is internal) and job record also writes a
webhook event in the deletion's transaction (added in 0.3.0): ``file.deleted`` and
``job.deleted`` with the id, the cause, the time and the receipt; never a name or
anything a client wrote. A deleted transcript writes ``transcript.deleted`` (added in 0.4.0)
with its job's id too, to the endpoint its job named. Only a row that was live writes one, so
a transcript deleted before its job is told once.

The caller commits, removes the blobs and then records how many went (``complete``):
the API before it answers, a worker right after its finishing transaction. A blob
that could not be removed belongs to no live file, so
the blob sweep removes it after ``BLOB_ORPHAN_GRACE_SECS``; its receipt then shows
fewer ``blobs_removed`` than ``blobs``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, delete, insert, select, update

from specivo_speech.core import webhook_events
from specivo_speech.core.errors import FileInUse
from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import clock, files, jobs, outbox, transcripts, url_fetches
from specivo_speech.store.repos._rows import changed, identity, one_or_none
from specivo_speech.store.repos.expiry import GoneJob
from specivo_speech.store.rows import DeletionReceiptRow, FileRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import deletion_receipts
from specivo_speech.store.types import utcnow


@dataclass(frozen=True)
class Asked:
    """Why and for whom: ``cause`` (``api``, ``delete_source``, ``retention``,
    ``job_delete``, ``expiry``, ``purge``), the key that asked, the job that did it, and for
    ``delete_files`` the transcripts that go with the files (an edit's ``delete_source``
    with the transcript it re-timed; added in 0.4.0)."""

    cause: str
    key_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    transcript_ids: tuple[uuid.UUID, ...] = ()


@dataclass(frozen=True)
class Deletion:
    """What a deletion marked: the receipt (None when nothing was live), the files, and
    the blob keys the caller removes."""

    receipt_id: uuid.UUID | None
    file_ids: list[uuid.UUID]
    keys: list[str]
    transcript_ids: list[uuid.UUID] = field(default_factory=list)


_NOTHING = Deletion(None, [], [])

# What each cause takes along with a file.
_ROLES_BY_CAUSE = {"retention": files.RECOGNITION_ONLY, "expiry": files.RECOGNITION_ONLY}


def _receipt(conn: Connection, tenant: TenantContext, asked: Asked, **values: Any) -> uuid.UUID:
    receipt_id = new_id()
    conn.execute(
        insert(deletion_receipts).values(
            **identity(receipt_id),
            tenant_id=tenant.tenant_id,
            cause=asked.cause,
            key_id=asked.key_id,
            job_id=asked.job_id,
            **{"file_ids": [], **values},
        )
    )
    return receipt_id


def _going(conn: Connection, tenant: TenantContext, root: FileRow, asked: Asked) -> list[FileRow] | None:
    """The root and what goes with it; None when a job reads any of them."""
    roles = _ROLES_BY_CAUSE.get(asked.cause, files.SAME_AUDIO_ROLES)
    going = [root, *files.cascade(conn, tenant, [root.id], roles)]
    if any(jobs.reads_file(conn, tenant, f.id, except_job=asked.job_id) for f in going):
        return None
    return going


def _live(conn: Connection, tenant: TenantContext, file_ids: Sequence[uuid.UUID]) -> list[FileRow]:
    found = [files.get(conn, tenant, file_id, lock="update") for file_id in file_ids]
    return [f for f in found if f is not None and f.status != "deleted"]


def _mark_files(conn: Connection, tenant: TenantContext, going: Sequence[FileRow]) -> None:
    for file in going:
        files.mark_deleted(conn, tenant, file.id)
    # A file being fetched: its sealed URL goes now, not at the fetch loop's next claim. Only
    # a pending file has an open fetch (a job's input never is: a worker deleting its source
    # touches no fetch).
    pending = [f.id for f in going if f.status == "pending"]
    if pending:
        url_fetches.close_for_files(conn, tenant, pending)


@tenant_scoped
def delete_files(
    conn: Connection,
    tenant: TenantContext,
    file_ids: Sequence[uuid.UUID],
    asked: Asked,
    *,
    skip_in_use: bool = False,
) -> Deletion:
    """Delete these files and what goes with them, as the module docstring says. Files
    that are missing or deleted already are skipped; nothing live: no receipt. A file
    a job reads raises ``FileInUse``, or with ``skip_in_use`` stays (with what goes
    with it) while the others go. ``asked.transcript_ids`` go with the files, on the same
    receipt, and stay when no file goes."""
    going: list[FileRow] = []
    seen: set[uuid.UUID] = set()
    for root in _live(conn, tenant, file_ids):
        if root.id in seen:
            continue
        group = _going(conn, tenant, root, asked)
        if group is None and not skip_in_use:
            raise FileInUse(str(root.id))
        for file in group or []:
            if file.id not in seen:
                seen.add(file.id)
                going.append(file)
    if not going:
        return _NOTHING
    _mark_files(conn, tenant, going)
    told = transcripts.mark_deleted(conn, tenant, asked.transcript_ids, by="api")
    keys = [f.blob_key for f in going if f.blob_key] + [t.blob_key for t in told]
    named: dict[str, Any] = {"transcript_ids": [str(t.id) for t in told]} if told else {}
    receipt_id = _receipt(conn, tenant, asked, file_ids=[str(f.id) for f in going], blobs=len(keys), **named)
    gone = Gone(asked.cause, receipt_id, clock.now(conn), _endpoint_of(conn, tenant, asked))
    _announce_files(conn, tenant, going, gone)
    if told:
        _announce_transcripts(conn, tenant, told, gone)
    return Deletion(receipt_id, [f.id for f in going], keys, transcript_ids=[t.id for t in told])


@tenant_scoped
def delete_transcripts(
    conn: Connection, tenant: TenantContext, transcript_ids: Sequence[uuid.UUID], asked: Asked
) -> Deletion:
    """Turn these live transcripts into tombstones with a receipt (cause ``expiry``:
    only those whose expiry has passed). Nothing live: no receipt."""
    by = "expiry" if asked.cause == "expiry" else "api"
    gone = transcripts.mark_deleted(conn, tenant, transcript_ids, by=by)
    if not gone:
        return _NOTHING
    ids = [g.id for g in gone]
    keys = [g.blob_key for g in gone]
    receipt_id = _receipt(conn, tenant, asked, transcript_ids=[str(i) for i in ids], blobs=len(keys))
    _announce_transcripts(conn, tenant, gone, Gone(asked.cause, receipt_id, clock.now(conn)))
    return Deletion(receipt_id, [], keys, transcript_ids=ids)


@tenant_scoped
def record_jobs(
    conn: Connection, tenant: TenantContext, gone_jobs: Sequence[GoneJob], asked: Asked
) -> uuid.UUID | None:
    """The receipt of deleted job records (no blobs: their content went before), and their
    ``job.deleted`` events."""
    if not gone_jobs:
        return None
    receipt_id = _receipt(conn, tenant, asked, job_ids=[str(j.id) for j in gone_jobs], completed_at=utcnow())
    announce_jobs(conn, tenant, gone_jobs, asked, receipt_id)
    return receipt_id


@tenant_scoped
def announce_jobs(
    conn: Connection, tenant: TenantContext, gone_jobs: Sequence[GoneJob], asked: Asked, receipt_id: uuid.UUID | None
) -> None:
    """The ``job.deleted`` events of deleted job records, each to the endpoint its job named."""
    gone = Gone(asked.cause, receipt_id, clock.now(conn))
    for job in gone_jobs:
        _announce(conn, tenant, webhook_events.JOB_DELETED, (job.id, job.webhook_endpoint_id), gone)


@dataclass(frozen=True)
class Gone:
    """What every event of one deletion says: why, its receipt, when (the database's clock)."""

    cause: str
    receipt_id: uuid.UUID | None
    at: datetime
    # The webhook endpoint of the job that did the deletion, if it named one.
    endpoint_id: uuid.UUID | None = None


def _endpoint_of(conn: Connection, tenant: TenantContext, asked: Asked) -> uuid.UUID | None:
    job = jobs.get(conn, tenant, asked.job_id) if asked.job_id is not None else None
    return job.webhook_endpoint_id if job is not None else None


# What an event is about: its id, and the endpoint it goes to (or None).
type _Subject = tuple[uuid.UUID, uuid.UUID | None]


def _announce(conn: Connection, tenant: TenantContext, event_type: str, subject: _Subject, gone: Gone) -> None:
    subject_id, endpoint_id = subject
    data = webhook_events.deleted(event_type, subject_id, cause=gone.cause, at=gone.at, receipt_id=gone.receipt_id)
    outbox.write(conn, tenant, outbox.NewEvent(event_type, subject_id, data, endpoint_id))


def _announce_files(conn: Connection, tenant: TenantContext, going: Sequence[FileRow], gone: Gone) -> None:
    """``file.deleted`` for each file a client knows (recognition audio is internal)."""
    for file in going:
        if file.role != "recognition":
            _announce(conn, tenant, webhook_events.FILE_DELETED, (file.id, gone.endpoint_id), gone)


def _announce_transcripts(
    conn: Connection, tenant: TenantContext, going: Sequence[transcripts.Gone], gone: Gone
) -> None:
    """``transcript.deleted`` for each, to the endpoint its job named."""
    named = jobs.webhook_endpoints_of(conn, tenant, {t.job_id for t in going})
    for t in going:
        data = webhook_events.transcript_deleted(
            t.id, t.job_id, cause=gone.cause, at=gone.at, receipt_id=gone.receipt_id
        )
        event = outbox.NewEvent(webhook_events.TRANSCRIPT_DELETED, t.id, data, named.get(t.job_id))
        outbox.write(conn, tenant, event)


@tenant_scoped
def record_purge(conn: Connection, tenant: TenantContext, counts: dict[str, int], blobs: int) -> uuid.UUID:
    """The one receipt a purged tenant keeps: how many rows of each table and how many
    blobs went."""
    return _receipt(
        conn, tenant, Asked("purge"), counts=counts, blobs=blobs, blobs_removed=blobs, completed_at=utcnow()
    )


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


@cross_tenant
def expire(conn: Connection, before: uuid.UUID, limit: int) -> int:
    """Delete up to ``limit`` receipts of every tenant written before ``before`` (an id
    bound, ``core.ids.time_bound``: receipts are kept for a time from when they were
    written); returns how many."""
    oldest = select(deletion_receipts.c.id).where(deletion_receipts.c.id < before)
    stmt = delete(deletion_receipts).where(
        deletion_receipts.c.id.in_(oldest.order_by(deletion_receipts.c.id).limit(limit))
    )
    return conn.execute(stmt).rowcount

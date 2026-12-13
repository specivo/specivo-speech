"""Files: media the service holds (uploads, their recognition audio, conversions, edits).

A derived file (``derived_from_id``) is made from another file of the same tenant: the
``recognition`` audio of an upload is one (at most one live copy per file: the unique
index ``uq_files_recognition_copy``), and so are the outputs of conversions and edits. A
copy expires with its source. Deleting a file deletes what holds the same audio with it
(``cascade``: its recognition audio and its conversions, and theirs); an edit's output
holds other audio and stays. A deleted file stays as a tombstone: id, role, size, probe
and times; its name, client reference, metadata and checksum are cleared.

Expiry (added in 0.2.0): an upload expires ``keep_after_use_secs`` after its last job
ended (the expiry sweep moves ``expires_at`` on, ``extend_expiry``), or at a fixed time
(``ttl_seconds``); a conversion's or an edit's output at a fixed time; a recognition copy
has none (it goes with its upload). An upload or output stored without a period (kept
until deleted) is marked ``keep_after_use_secs = KEPT`` (0), so ``retention backfill``
tells it from a row stored before 0.2.0 (both have no ``expires_at``). The housekeeper
finds what is due (``expired``) and deletes it through ``deletions``; a tombstone no job
and no file refers to any more is removed after a while (``tombstones``,
``delete_tombstones``).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, and_, exists, insert, or_, select, update
from sqlalchemy import delete as sql_delete

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import RowLock, all_rows, changed, identity, locked, one, one_or_none
from specivo_speech.store.rows import BlobRef, FileRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import files, jobs
from specivo_speech.store.types import utc_after, utcnow


@dataclass(frozen=True)
class NewFile:
    """A stored upload: its content is written before the row."""

    id: uuid.UUID
    blob_key: str
    size: int
    sha256: str
    filename: str | None = None
    client_ref: str | None = None
    metadata: dict[str, Any] | None = None
    # Seconds until it expires (None: kept until deleted); ``after_use``: counted again
    # from the end of each job that reads it.
    keep_secs: int | None = None
    after_use: bool = False
    # False: no ``file.expiring`` event about it.
    notify_before_expiry: bool = True


def _expiry(keep_secs: int | None) -> Any:
    return None if keep_secs is None else utc_after(keep_secs)


# ``keep_after_use_secs`` of a file kept until deleted by its period (no ``expires_at``).
KEPT = 0


def _after_use(keep_secs: int | None, after_use: bool) -> int | None:
    if keep_secs is None:
        return KEPT
    return keep_secs if after_use else None


_COLUMNS = (
    files.c.id,
    files.c.tenant_id,
    files.c.status,
    files.c.role,
    files.c.blob_key,
    files.c.bytes,
    files.c.sha256,
    files.c.filename,
    files.c.client_ref,
    files.c.metadata,
    files.c.expires_at,
    files.c.deleted_at,
    files.c.created_at,
    files.c.updated_at,
    files.c.media,
    files.c.derived_from_id,
    files.c.keep_after_use_secs,
    files.c.notify_before_expiry,
    # ``expires_at`` has passed, on the database's clock when the row was read.
    and_(files.c.expires_at.is_not(None), files.c.expires_at <= utcnow()).label("expired"),
)

# Roles of the copies that hold a file's own audio: deleted with it.
SAME_AUDIO_ROLES = ("recognition", "converted")
# What a job's source retention takes along: a client's own conversions stay.
RECOGNITION_ONLY = ("recognition",)


@dataclass(frozen=True)
class NewDerivedFile:
    """A file a worker made from another one: its content is written before the row."""

    id: uuid.UUID
    derived_from_id: uuid.UUID
    role: str
    blob_key: str
    size: int
    sha256: str
    media: dict[str, Any] | None = None
    # Seconds until it expires (an output); None: kept until deleted, or (a recognition
    # copy) deleted with its source.
    keep_secs: int | None = None


@tenant_scoped
def create(conn: Connection, tenant: TenantContext, new: NewFile) -> FileRow:
    """Record a stored upload (``ready``): call after its content is written."""
    stmt = (
        insert(files)
        .values(
            **identity(new.id),
            tenant_id=tenant.tenant_id,
            status="ready",
            role="source",
            blob_key=new.blob_key,
            bytes=new.size,
            sha256=new.sha256,
            filename=new.filename,
            client_ref=new.client_ref,
            metadata=new.metadata,
            expires_at=_expiry(new.keep_secs),
            keep_after_use_secs=_after_use(new.keep_secs, new.after_use),
            notify_before_expiry=new.notify_before_expiry,
        )
        .returning(*_COLUMNS)
    )
    return one(conn, stmt, FileRow)


@dataclass(frozen=True)
class NewPendingFile:
    """A file whose content comes later (fetch by URL, added in 0.4.0): no blob yet."""

    id: uuid.UUID
    filename: str | None = None
    client_ref: str | None = None
    metadata: dict[str, Any] | None = None
    keep_secs: int | None = None
    after_use: bool = False
    notify_before_expiry: bool = True


@tenant_scoped
def create_pending(conn: Connection, tenant: TenantContext, new: NewPendingFile) -> FileRow:
    """Record a ``pending`` source whose content is fetched later (``mark_fetched``)."""
    stmt = (
        insert(files)
        .values(
            **identity(new.id),
            tenant_id=tenant.tenant_id,
            status="pending",
            role="source",
            filename=new.filename,
            client_ref=new.client_ref,
            metadata=new.metadata,
            expires_at=_expiry(new.keep_secs),
            keep_after_use_secs=_after_use(new.keep_secs, new.after_use),
            notify_before_expiry=new.notify_before_expiry,
        )
        .returning(*_COLUMNS)
    )
    return one(conn, stmt, FileRow)


@dataclass(frozen=True)
class StoredContent:
    blob_key: str
    size: int
    sha256: str


@tenant_scoped
def mark_fetched(conn: Connection, tenant: TenantContext, file_id: uuid.UUID, content: StoredContent) -> bool:
    """A ``pending`` file's content is stored: ``ready``. False when it is no longer pending."""
    stmt = (
        update(files)
        .where(files.c.tenant_id == tenant.tenant_id, files.c.id == file_id, files.c.status == "pending")
        .values(
            status="ready", blob_key=content.blob_key, bytes=content.size, sha256=content.sha256, updated_at=utcnow()
        )
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def mark_failed(conn: Connection, tenant: TenantContext, file_id: uuid.UUID) -> bool:
    """A ``pending`` file's content could not be had: ``failed``. False when it is no longer pending."""
    stmt = (
        update(files)
        .where(files.c.tenant_id == tenant.tenant_id, files.c.id == file_id, files.c.status == "pending")
        .values(status="failed", updated_at=utcnow())
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def create_derived(conn: Connection, tenant: TenantContext, new: NewDerivedFile) -> FileRow:
    """Record a stored derived file (``ready``): call after its content is written."""
    stmt = (
        insert(files)
        .values(
            **identity(new.id),
            tenant_id=tenant.tenant_id,
            status="ready",
            role=new.role,
            derived_from_id=new.derived_from_id,
            blob_key=new.blob_key,
            bytes=new.size,
            sha256=new.sha256,
            media=new.media,
            expires_at=_expiry(new.keep_secs),
            # A recognition copy goes with its source: no period of its own to mark.
            keep_after_use_secs=None if new.role == "recognition" else _after_use(new.keep_secs, False),
        )
        .returning(*_COLUMNS)
    )
    return one(conn, stmt, FileRow)


@tenant_scoped
def set_media(conn: Connection, tenant: TenantContext, file_id: uuid.UUID, media: dict[str, Any]) -> bool:
    """Store a file's probe result."""
    stmt = (
        update(files)
        .where(files.c.tenant_id == tenant.tenant_id, files.c.id == file_id)
        .values(media=media, updated_at=utcnow())
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def recognition_copy(conn: Connection, tenant: TenantContext, file_id: uuid.UUID) -> FileRow | None:
    """The newest ready ``recognition`` audio made from the file, if any."""
    stmt = (
        select(*_COLUMNS)
        .where(
            files.c.tenant_id == tenant.tenant_id,
            files.c.derived_from_id == file_id,
            files.c.role == "recognition",
            files.c.status == "ready",
        )
        .order_by(files.c.id.desc())
        .limit(1)
    )
    return one_or_none(conn, stmt, FileRow)


@tenant_scoped
def derived_copies(
    conn: Connection,
    tenant: TenantContext,
    file_ids: Collection[uuid.UUID],
    lock: RowLock = None,
    roles: Sequence[str] = SAME_AUDIO_ROLES,
) -> list[FileRow]:
    """The copies of these files that hold their audio (of ``roles``) and are not
    deleted yet. ``lock="update"`` waits for a job being created from a copy (it
    holds the copy ``FOR SHARE``), so a check after it sees that job."""
    if not file_ids:
        return []
    stmt = select(*_COLUMNS).where(
        files.c.tenant_id == tenant.tenant_id,
        files.c.derived_from_id.in_(list(file_ids)),
        files.c.role.in_(list(roles)),
        files.c.status != "deleted",
    )
    return all_rows(conn, locked(stmt.order_by(files.c.id), lock), FileRow)


@tenant_scoped
def cascade(
    conn: Connection,
    tenant: TenantContext,
    file_ids: Collection[uuid.UUID],
    roles: Sequence[str] = SAME_AUDIO_ROLES,
) -> list[FileRow]:
    """Every live file that holds the same audio as these and goes with them: their
    copies of ``roles``, and the copies of those, level by level. Locked ``FOR UPDATE``
    (they are about to be deleted)."""
    found: list[FileRow] = []
    seen = set(file_ids)
    level = list(file_ids)
    # Until a level is empty: ``seen`` ends it (``derived_from`` makes a tree), however
    # deep a chain of conversions of conversions goes.
    while level:
        copies = [c for c in derived_copies(conn, tenant, level, "update", roles) if c.id not in seen]
        found += copies
        seen.update(c.id for c in copies)
        level = [c.id for c in copies]
    return found


@tenant_scoped
def get(conn: Connection, tenant: TenantContext, file_id: uuid.UUID, lock: RowLock = None) -> FileRow | None:
    """The file; ``lock``: ``share`` keeps it from being deleted until the transaction ends
    (a job that reads it is being created), ``update`` waits for those (a delete)."""
    stmt = locked(select(*_COLUMNS).where(files.c.tenant_id == tenant.tenant_id, files.c.id == file_id), lock)
    return one_or_none(conn, stmt, FileRow)


@dataclass(frozen=True)
class ScannedFile:
    """What a list scan reads of each file: enough to filter, not the whole row."""

    id: uuid.UUID
    role: str
    status: str


@tenant_scoped
def scan(
    conn: Connection,
    tenant: TenantContext,
    *,
    before: uuid.UUID | None,
    client_ref: str | None,
    budget: int,
) -> list[ScannedFile]:
    """Up to ``budget`` files, newest first, below ``before``; the caller filters the rest
    (so a filtered list reads a bounded number of rows per page)."""
    stmt = select(files.c.id, files.c.role, files.c.status).where(files.c.tenant_id == tenant.tenant_id)
    if before is not None:
        stmt = stmt.where(files.c.id < before)
    if client_ref is not None:
        stmt = stmt.where(files.c.client_ref == client_ref)
    return all_rows(conn, stmt.order_by(files.c.id.desc()).limit(budget), ScannedFile)


@tenant_scoped
def get_many(conn: Connection, tenant: TenantContext, file_ids: Collection[uuid.UUID]) -> list[FileRow]:
    """These files, newest first."""
    if not file_ids:
        return []
    stmt = (
        select(*_COLUMNS)
        .where(files.c.tenant_id == tenant.tenant_id, files.c.id.in_(list(file_ids)))
        .order_by(files.c.id.desc())
    )
    return all_rows(conn, stmt, FileRow)


@tenant_scoped
def mark_deleted(conn: Connection, tenant: TenantContext, file_id: uuid.UUID) -> bool:
    """The content is gone; the row stays as a tombstone while jobs refer to it, without
    the file's name, client reference, metadata or checksum."""
    stmt = (
        update(files)
        .where(files.c.tenant_id == tenant.tenant_id, files.c.id == file_id, files.c.status != "deleted")
        .values(
            status="deleted",
            deleted_at=utcnow(),
            updated_at=utcnow(),
            filename=None,
            client_ref=None,
            metadata=None,
            sha256=None,
        )
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def delete(conn: Connection, tenant: TenantContext, file_id: uuid.UUID) -> bool:
    """Delete the row (refused by the database while a job refers to it)."""
    stmt = sql_delete(files).where(files.c.tenant_id == tenant.tenant_id, files.c.id == file_id)
    return changed(conn.execute(stmt))


# A file whose content is stored: its blob must exist.
_STORED = "ready"


@tenant_scoped
def live_blob_keys(conn: Connection, tenant: TenantContext, file_ids: Collection[uuid.UUID]) -> set[str]:
    """The blob keys of these files whose content is still wanted (any status but
    ``deleted``): the blob sweep keeps them."""
    if not file_ids:
        return set()
    stmt = select(files.c.blob_key).where(
        files.c.tenant_id == tenant.tenant_id,
        files.c.id.in_(list(file_ids)),
        files.c.status != "deleted",
        files.c.blob_key.is_not(None),
    )
    return {key for key in conn.execute(stmt).scalars() if key}


@cross_tenant
def stored_after(conn: Connection, after: uuid.UUID | None, limit: int) -> list[BlobRef]:
    """Files of every tenant whose content should be stored, in id order after
    ``after`` (the blob sweep's check for missing blobs; reads the primary key)."""
    stmt = select(files.c.tenant_id, files.c.id, files.c.blob_key).where(
        files.c.status == _STORED, files.c.blob_key.is_not(None)
    )
    if after is not None:
        stmt = stmt.where(files.c.id > after)
    return all_rows(conn, stmt.order_by(files.c.id).limit(limit), BlobRef)


@tenant_scoped
def is_stored(conn: Connection, tenant: TenantContext, file_id: uuid.UUID, blob_key: str) -> bool:
    """The file still says its content is stored under ``blob_key``."""
    stmt = select(files.c.id).where(
        files.c.tenant_id == tenant.tenant_id,
        files.c.id == file_id,
        files.c.status == _STORED,
        files.c.blob_key == blob_key,
    )
    return conn.execute(stmt).first() is not None


# -- expiry (the housekeeper) --------------------------------------------------------


@dataclass(frozen=True)
class Due:
    """A row of some tenant the housekeeper should look at."""

    tenant_id: uuid.UUID
    id: uuid.UUID


@cross_tenant
def expired(conn: Connection, limit: int, exclude: Collection[uuid.UUID] = ()) -> list[Due]:
    """Live files of every tenant whose ``expires_at`` has passed, the oldest first
    (``ix_files_expires_at``); ``exclude``: ids a run looked at already."""
    stmt = (
        select(files.c.tenant_id, files.c.id)
        .where(files.c.status != "deleted", files.c.expires_at.is_not(None), files.c.expires_at <= utcnow())
        .order_by(files.c.expires_at)
        .limit(limit)
    )
    if exclude:
        stmt = stmt.where(files.c.id.notin_(list(exclude)))
    return all_rows(conn, stmt, Due)


@dataclass(frozen=True)
class Expiring:
    id: uuid.UUID
    expires_at: datetime


@tenant_scoped
def expiring(conn: Connection, tenant: TenantContext, within_secs: float, limit: int) -> list[Expiring]:
    """The tenant's live files (not recognition audio, nor one whose client asked for no
    notice) that expire within ``within_secs`` and have no notice for that expiry yet,
    soonest first, locked (skipping those another housekeeper holds)."""
    stmt = (
        select(files.c.id, files.c.expires_at)
        .where(
            files.c.tenant_id == tenant.tenant_id,
            files.c.status != "deleted",
            files.c.role != "recognition",
            files.c.notify_before_expiry,
            files.c.expires_at.is_not(None),
            files.c.expires_at > utcnow(),
            files.c.expires_at <= utc_after(within_secs),
            or_(files.c.expiry_notice_for.is_(None), files.c.expiry_notice_for != files.c.expires_at),
        )
        .order_by(files.c.expires_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return all_rows(conn, stmt, Expiring)


@tenant_scoped
def mark_expiry_noticed(conn: Connection, tenant: TenantContext, file_id: uuid.UUID, expires_at: datetime) -> bool:
    """The ``file.expiring`` event for this expiry is written."""
    stmt = (
        update(files)
        .where(files.c.tenant_id == tenant.tenant_id, files.c.id == file_id)
        .values(expiry_notice_for=expires_at)
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def last_use(conn: Connection, tenant: TenantContext, file_id: uuid.UUID) -> datetime | None:
    """When the last job that read the file ended (None: none ended)."""
    stmt = select(jobs.c.finished_at).where(
        jobs.c.tenant_id == tenant.tenant_id, jobs.c.input_file_id == file_id, jobs.c.finished_at.is_not(None)
    )
    return conn.execute(stmt.order_by(jobs.c.finished_at.desc()).limit(1)).scalar()


@tenant_scoped
def extend_expiry(conn: Connection, tenant: TenantContext, file_id: uuid.UUID, until: datetime) -> bool:
    """Move a live file's expiry on to ``until`` (never earlier): a time on the database's
    clock (``clock.now`` plus a period, or a stored time), as SQL compares it with ``utcnow()``."""
    stmt = (
        update(files)
        .where(
            files.c.tenant_id == tenant.tenant_id,
            files.c.id == file_id,
            files.c.status != "deleted",
            files.c.expires_at < until,
        )
        .values(expires_at=until, updated_at=utcnow())
    )
    return changed(conn.execute(stmt))


@cross_tenant
def tombstones(conn: Connection, older_than_secs: float, limit: int, exclude: Collection[uuid.UUID] = ()) -> list[Due]:
    """Files of every tenant deleted more than ``older_than_secs`` ago that no job reads
    and no file was made from, the oldest first (``ix_files_deleted_at``). Tombstones
    still referred to are left out, so they never hold the head of the queue."""
    child = files.alias("child")
    read = exists().where(jobs.c.tenant_id == files.c.tenant_id, jobs.c.input_file_id == files.c.id)
    made_from = exists().where(child.c.tenant_id == files.c.tenant_id, child.c.derived_from_id == files.c.id)
    stmt = (
        select(files.c.tenant_id, files.c.id)
        .where(
            files.c.status == "deleted",
            files.c.deleted_at < utc_after(-older_than_secs),
            ~read,
            ~made_from,
        )
        .order_by(files.c.deleted_at)
        .limit(limit)
    )
    if exclude:
        stmt = stmt.where(files.c.id.notin_(list(exclude)))
    return all_rows(conn, stmt, Due)


@tenant_scoped
def delete_tombstones(conn: Connection, tenant: TenantContext, file_ids: Collection[uuid.UUID]) -> list[uuid.UUID]:
    """Delete the rows of these deleted files that no job reads and no file was made
    from (those stay until their job or copy is gone); returns the ids deleted."""
    if not file_ids:
        return []
    ids = list(file_ids)
    read = select(jobs.c.input_file_id).where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.input_file_id.in_(ids))
    made_from = select(files.c.derived_from_id).where(
        files.c.tenant_id == tenant.tenant_id, files.c.derived_from_id.in_(ids)
    )
    referenced = set(conn.execute(read).scalars()) | set(conn.execute(made_from).scalars())
    free = [i for i in ids if i not in referenced]
    if not free:
        return []
    # A reference added meanwhile is refused by the foreign keys (RESTRICT); no job or
    # copy is ever made from a deleted file.
    stmt = (
        sql_delete(files)
        .where(files.c.tenant_id == tenant.tenant_id, files.c.id.in_(free), files.c.status == "deleted")
        .returning(files.c.id)
    )
    return list(conn.execute(stmt).scalars())

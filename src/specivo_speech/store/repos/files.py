"""Files: media the service holds (uploads, their recognition audio; conversions and edits later).

A derived file (``derived_from_id``) is made from another file of the same tenant: the
``recognition`` audio of an upload is one (at most one live copy per file: the unique
index ``uq_files_recognition_copy``). A copy expires with its source, and deleting a
file deletes its derived copies that hold the same audio (``derived_copies``).
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, insert, select, update
from sqlalchemy import delete as sql_delete

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import RowLock, all_rows, changed, identity, locked, one, one_or_none
from specivo_speech.store.rows import BlobRef, FileRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import files
from specivo_speech.store.types import utcnow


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
)

# Roles of the copies that hold a file's own audio: deleted with it.
SAME_AUDIO_ROLES = ("recognition",)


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
    # A copy expires with its source.
    expires_at: datetime | None = None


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
        )
        .returning(*_COLUMNS)
    )
    return one(conn, stmt, FileRow)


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
            expires_at=new.expires_at,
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
def derived_copies(conn: Connection, tenant: TenantContext, file_id: uuid.UUID, lock: RowLock = None) -> list[FileRow]:
    """The file's copies that hold its own audio (``SAME_AUDIO_ROLES``) and are not
    deleted yet: they go when the file goes. ``lock="update"`` waits for a job being
    created from a copy (it holds the copy ``FOR SHARE``), so a check after it sees
    that job."""
    stmt = select(*_COLUMNS).where(
        files.c.tenant_id == tenant.tenant_id,
        files.c.derived_from_id == file_id,
        files.c.role.in_(SAME_AUDIO_ROLES),
        files.c.status != "deleted",
    )
    return all_rows(conn, locked(stmt.order_by(files.c.id), lock), FileRow)


@tenant_scoped
def delete_copies(conn: Connection, tenant: TenantContext, file_id: uuid.UUID) -> list[str]:
    """Mark the file's same-audio copies deleted (the file itself is going); the blob
    keys to remove once the transaction is committed."""
    keys: list[str] = []
    for copy in derived_copies(conn, tenant, file_id):
        if mark_deleted(conn, tenant, copy.id) and copy.blob_key:
            keys.append(copy.blob_key)
    return keys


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
    """The content is gone; the row stays as a tombstone while jobs refer to it."""
    stmt = (
        update(files)
        .where(files.c.tenant_id == tenant.tenant_id, files.c.id == file_id, files.c.status != "deleted")
        .values(status="deleted", deleted_at=utcnow(), updated_at=utcnow())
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

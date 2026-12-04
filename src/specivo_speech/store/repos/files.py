"""Files: media the service holds (uploads now; conversions and edits later)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import Connection, insert, select, update
from sqlalchemy import delete as sql_delete

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import changed, one, one_or_none
from specivo_speech.store.rows import FileRow
from specivo_speech.store.scope import tenant_scoped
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
    files.c.deleted_at,
    files.c.created_at,
    files.c.updated_at,
)


@tenant_scoped
def create(conn: Connection, tenant: TenantContext, new: NewFile) -> FileRow:
    """Record a stored upload (``ready``): call after its content is written."""
    stmt = (
        insert(files)
        .values(
            id=new.id,
            tenant_id=tenant.tenant_id,
            status="ready",
            role="source",
            blob_key=new.blob_key,
            bytes=new.size,
            sha256=new.sha256,
            filename=new.filename,
            client_ref=new.client_ref,
        )
        .returning(*_COLUMNS)
    )
    return one(conn, stmt, FileRow)


@tenant_scoped
def get(conn: Connection, tenant: TenantContext, file_id: uuid.UUID) -> FileRow | None:
    stmt = select(*_COLUMNS).where(files.c.tenant_id == tenant.tenant_id, files.c.id == file_id)
    return one_or_none(conn, stmt, FileRow)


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

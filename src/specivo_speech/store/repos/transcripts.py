"""Transcripts: the row of a stored transcript document (the content is a blob)."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import Connection, insert, select

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import all_rows, identity, one, one_or_none
from specivo_speech.store.rows import BlobRef, TranscriptRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import transcripts

_COLUMNS = tuple(transcripts.c[f] for f in TranscriptRow.__dataclass_fields__)


@dataclass(frozen=True)
class NewTranscript:
    id: uuid.UUID
    job_id: uuid.UUID
    blob_key: str
    size: int
    sha256: str
    json_bytes: int
    format_version: int
    languages: list[str] | None = None
    duration_ms: int | None = None
    segment_count: int | None = None


@tenant_scoped
def create(conn: Connection, tenant: TenantContext, new: NewTranscript) -> TranscriptRow:
    stmt = (
        insert(transcripts)
        .values(
            **identity(new.id),
            tenant_id=tenant.tenant_id,
            job_id=new.job_id,
            blob_key=new.blob_key,
            bytes=new.size,
            sha256=new.sha256,
            json_bytes=new.json_bytes,
            format_version=new.format_version,
            languages=new.languages,
            duration_ms=new.duration_ms,
            segment_count=new.segment_count,
        )
        .returning(*_COLUMNS)
    )
    return one(conn, stmt, TranscriptRow)


@tenant_scoped
def get(conn: Connection, tenant: TenantContext, transcript_id: uuid.UUID) -> TranscriptRow | None:
    stmt = select(*_COLUMNS).where(transcripts.c.tenant_id == tenant.tenant_id, transcripts.c.id == transcript_id)
    return one_or_none(conn, stmt, TranscriptRow)


@tenant_scoped
def blob_keys(conn: Connection, tenant: TenantContext, transcript_ids: Collection[uuid.UUID]) -> set[str]:
    """The blob keys of those of these transcripts that still have a row."""
    if not transcript_ids:
        return set()
    stmt = select(transcripts.c.blob_key).where(
        transcripts.c.tenant_id == tenant.tenant_id, transcripts.c.id.in_(list(transcript_ids))
    )
    return set(conn.execute(stmt).scalars())


@cross_tenant
def stored_after(conn: Connection, after: uuid.UUID | None, limit: int) -> list[BlobRef]:
    """Transcripts of every tenant in id order after ``after`` (the blob sweep's check
    for missing blobs; reads the primary key)."""
    stmt = select(transcripts.c.tenant_id, transcripts.c.id, transcripts.c.blob_key)
    if after is not None:
        stmt = stmt.where(transcripts.c.id > after)
    return all_rows(conn, stmt.order_by(transcripts.c.id).limit(limit), BlobRef)


@tenant_scoped
def is_stored(conn: Connection, tenant: TenantContext, transcript_id: uuid.UUID, blob_key: str) -> bool:
    """The transcript's row still exists and names ``blob_key``."""
    stmt = select(transcripts.c.id).where(
        transcripts.c.tenant_id == tenant.tenant_id,
        transcripts.c.id == transcript_id,
        transcripts.c.blob_key == blob_key,
    )
    return conn.execute(stmt).first() is not None

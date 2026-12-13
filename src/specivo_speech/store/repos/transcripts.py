"""Transcripts: the row of a stored transcript document (the content is a blob).

A transcript expires ``keep_secs`` after it was stored (added in 0.2.0). A deleted one
(by expiry or ``DELETE /v1/transcripts/{id}``) stays as a tombstone with its job:
``deleted_at`` and ``deleted_by`` set, its blob gone; it goes when the job's record goes.
Only live rows count as stored for the blob sweep.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Connection, insert, select, update

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import all_rows, identity, one_or_none
from specivo_speech.store.rows import BlobRef, TranscriptRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import transcripts
from specivo_speech.store.types import utc_after, utcnow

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
    # Seconds until it expires; None: kept until deleted.
    keep_secs: int | None = None


@tenant_scoped
def create(conn: Connection, tenant: TenantContext, new: NewTranscript) -> None:
    conn.execute(
        insert(transcripts).values(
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
            expires_at=None if new.keep_secs is None else utc_after(new.keep_secs),
        )
    )


@tenant_scoped
def get(conn: Connection, tenant: TenantContext, transcript_id: uuid.UUID) -> TranscriptRow | None:
    stmt = select(*_COLUMNS).where(transcripts.c.tenant_id == tenant.tenant_id, transcripts.c.id == transcript_id)
    return one_or_none(conn, stmt, TranscriptRow)


@dataclass(frozen=True)
class Source:
    """What the media worker may read of a transcript (its database role: these columns)."""

    id: uuid.UUID
    job_id: uuid.UUID
    blob_key: str
    json_bytes: int
    deleted_at: datetime | None


@tenant_scoped
def source_of_edit(conn: Connection, tenant: TenantContext, transcript_id: uuid.UUID) -> Source | None:
    """The transcript an edit carries onto its output, kept as it is until the transaction
    ends. Added in 0.4.0."""
    stmt = select(*(transcripts.c[f] for f in Source.__dataclass_fields__)).where(
        transcripts.c.tenant_id == tenant.tenant_id, transcripts.c.id == transcript_id
    )
    return one_or_none(conn, stmt.with_for_update(), Source)


@tenant_scoped
def expiries(
    conn: Connection, tenant: TenantContext, transcript_ids: Collection[uuid.UUID]
) -> dict[uuid.UUID, datetime]:
    """When each of these transcripts expires, for those still live that expire (a deleted
    one, or one kept until deleted, is left out). Added in 0.3.0, for a job's ``result``."""
    if not transcript_ids:
        return {}
    stmt = select(transcripts.c.id, transcripts.c.expires_at).where(
        transcripts.c.tenant_id == tenant.tenant_id,
        transcripts.c.id.in_(list(transcript_ids)),
        transcripts.c.deleted_at.is_(None),
        transcripts.c.expires_at.is_not(None),
    )
    return {row.id: row.expires_at for row in conn.execute(stmt)}


@tenant_scoped
def blob_keys(conn: Connection, tenant: TenantContext, transcript_ids: Collection[uuid.UUID]) -> set[str]:
    """The blob keys of those of these transcripts that still have a live row."""
    if not transcript_ids:
        return set()
    stmt = select(transcripts.c.blob_key).where(
        transcripts.c.tenant_id == tenant.tenant_id,
        transcripts.c.id.in_(list(transcript_ids)),
        transcripts.c.deleted_at.is_(None),
    )
    return set(conn.execute(stmt).scalars())


@cross_tenant
def stored_after(conn: Connection, after: uuid.UUID | None, limit: int) -> list[BlobRef]:
    """Transcripts of every tenant in id order after ``after`` (the blob sweep's check
    for missing blobs; reads the primary key)."""
    stmt = select(transcripts.c.tenant_id, transcripts.c.id, transcripts.c.blob_key).where(
        transcripts.c.deleted_at.is_(None)
    )
    if after is not None:
        stmt = stmt.where(transcripts.c.id > after)
    return all_rows(conn, stmt.order_by(transcripts.c.id).limit(limit), BlobRef)


@tenant_scoped
def is_stored(conn: Connection, tenant: TenantContext, transcript_id: uuid.UUID, blob_key: str) -> bool:
    """The transcript's row is still live and names ``blob_key``."""
    stmt = select(transcripts.c.id).where(
        transcripts.c.tenant_id == tenant.tenant_id,
        transcripts.c.id == transcript_id,
        transcripts.c.blob_key == blob_key,
        transcripts.c.deleted_at.is_(None),
    )
    return conn.execute(stmt).first() is not None


@dataclass(frozen=True)
class Due:
    tenant_id: uuid.UUID
    id: uuid.UUID


@cross_tenant
def expired(conn: Connection, limit: int, exclude: Collection[uuid.UUID] = ()) -> list[Due]:
    """Live transcripts of every tenant whose ``expires_at`` has passed, the oldest
    first (``ix_transcripts_expires_at``)."""
    stmt = (
        select(transcripts.c.tenant_id, transcripts.c.id)
        .where(
            transcripts.c.deleted_at.is_(None),
            transcripts.c.expires_at.is_not(None),
            transcripts.c.expires_at <= utcnow(),
        )
        .order_by(transcripts.c.expires_at)
        .limit(limit)
    )
    if exclude:
        stmt = stmt.where(transcripts.c.id.notin_(list(exclude)))
    return all_rows(conn, stmt, Due)


@dataclass(frozen=True)
class Gone:
    id: uuid.UUID
    job_id: uuid.UUID
    blob_key: str


@tenant_scoped
def mark_deleted(
    conn: Connection, tenant: TenantContext, transcript_ids: Collection[uuid.UUID], *, by: str
) -> list[Gone]:
    """Turn these live transcripts into tombstones; ``by="expiry"`` only those whose
    expiry has passed. Returns what changed (the caller removes the blobs)."""
    if not transcript_ids:
        return []
    stmt = update(transcripts).where(
        transcripts.c.tenant_id == tenant.tenant_id,
        transcripts.c.id.in_(list(transcript_ids)),
        transcripts.c.deleted_at.is_(None),
    )
    if by == "expiry":
        stmt = stmt.where(transcripts.c.expires_at <= utcnow())
    # The checksum goes too (it could confirm a guessed text), as on a file's tombstone.
    stmt = stmt.values(deleted_at=utcnow(), deleted_by=by, sha256="").returning(
        transcripts.c.id, transcripts.c.job_id, transcripts.c.blob_key
    )
    return all_rows(conn, stmt, Gone)

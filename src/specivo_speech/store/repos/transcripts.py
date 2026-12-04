"""Transcripts: the row of a stored transcript document (the content is a blob)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import Connection, insert, select

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import one, one_or_none
from specivo_speech.store.rows import TranscriptRow
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import transcripts

_COLUMNS = tuple(transcripts.c[f] for f in TranscriptRow.__dataclass_fields__)


@dataclass(frozen=True)
class NewTranscript:
    id: uuid.UUID
    job_id: uuid.UUID
    blob_key: str
    size: int
    sha256: str
    format_version: int
    languages: list[str] | None = None
    duration_ms: int | None = None
    segment_count: int | None = None


@tenant_scoped
def create(conn: Connection, tenant: TenantContext, new: NewTranscript) -> TranscriptRow:
    stmt = (
        insert(transcripts)
        .values(
            id=new.id,
            tenant_id=tenant.tenant_id,
            job_id=new.job_id,
            blob_key=new.blob_key,
            bytes=new.size,
            sha256=new.sha256,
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

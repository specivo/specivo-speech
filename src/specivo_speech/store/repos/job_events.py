"""A job's history: claimed, stages, retries, recovery, end. Ids and numbers, never content."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import Connection, insert, select

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import all_rows
from specivo_speech.store.rows import JobEventRow
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import job_events


@tenant_scoped
def add(
    conn: Connection, tenant: TenantContext, job_id: uuid.UUID, kind: str, data: dict[str, Any] | None = None
) -> None:
    conn.execute(insert(job_events).values(tenant_id=tenant.tenant_id, job_id=job_id, kind=kind, data=data))


@tenant_scoped
def list_for_job(conn: Connection, tenant: TenantContext, job_id: uuid.UUID, limit: int = 500) -> list[JobEventRow]:
    """The job's events, newest first."""
    stmt = (
        select(job_events.c.id, job_events.c.job_id, job_events.c.at, job_events.c.kind, job_events.c.data)
        .where(job_events.c.tenant_id == tenant.tenant_id, job_events.c.job_id == job_id)
        .order_by(job_events.c.id.desc())
        .limit(limit)
    )
    return all_rows(conn, stmt, JobEventRow)

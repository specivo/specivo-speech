"""``GET /v1/admin/audit-log``: the deployment's audit log, newest first (operator only).
Every read is itself recorded (``audit_log.read``)."""

from __future__ import annotations

from dataclasses import asdict

from sqlalchemy import Connection

from specivo_speech.api.v1 import paging
from specivo_speech.api.v1.schemas.admin import AuditEntry, AuditLogPage, AuditLogQuery
from specivo_speech.api.v1.services import audit_trail
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import audit


def _page(conn: Connection, where: audit.AuditFilter, query: AuditLogQuery) -> list[audit.AuditRow]:
    rows = audit.page(conn, where, query.limit + 1)
    audit_trail.record(
        conn,
        audit.Action.AUDIT_LOG_READ,
        None,
        tenant_id=query.tenant_id,
        action=query.action,
        limit=query.limit,
        rows=min(len(rows), query.limit),
    )
    return rows


async def page(query: AuditLogQuery) -> AuditLogPage:
    filters = paging.digest(query.model_dump(mode="json", exclude={"limit", "cursor"}))
    before = paging.decode_int(query.cursor, filters)
    where = audit.AuditFilter(
        tenant_id=query.tenant_id, action=query.action, since=query.since, until=query.until, before_id=before
    )
    async with abegin() as conn:
        rows = await conn.run_sync(_page, where, query)
    shown, more = rows[: query.limit], len(rows) > query.limit
    cursor = paging.encode(shown[-1].id, filters) if more else None
    return AuditLogPage(data=[AuditEntry(**asdict(r)) for r in shown], next_cursor=cursor)

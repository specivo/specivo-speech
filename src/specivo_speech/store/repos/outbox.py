"""The transactional outbox: events written in the transaction of the change they report.

The webhook dispatcher (``webhooks.dispatch``) finds the undispatched ones across tenants
(``pending``), then takes each in a transaction of its tenant (``take``, a row lock that
skips a row another housekeeper holds), fans it out into deliveries and marks it
dispatched in that same transaction.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, delete, insert, select, update

from specivo_speech.core.ids import new_id, time_bound
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import all_rows, changed, identity, one_or_none, tenant_active
from specivo_speech.store.rows import OutboxEventRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import jobs, outbox_events
from specivo_speech.store.types import utcnow


@dataclass(frozen=True, slots=True)
class NewEvent:
    """An event to write. ``endpoint_id``: the endpoint it goes to, when the writer knows
    it (else the fan-out decides: the job's endpoint, the tenant's default, or all)."""

    type: str
    subject_id: uuid.UUID | None
    payload: dict[str, Any]
    endpoint_id: uuid.UUID | None = None


@tenant_scoped
def write(conn: Connection, tenant: TenantContext, event: NewEvent) -> uuid.UUID:
    event_id = new_id()
    conn.execute(
        insert(outbox_events).values(
            **identity(event_id),
            tenant_id=tenant.tenant_id,
            type=event.type,
            subject_id=event.subject_id,
            payload=event.payload,
            endpoint_id=event.endpoint_id,
        )
    )
    return event_id


@tenant_scoped
def add(
    conn: Connection,
    tenant: TenantContext,
    *,
    event_type: str,
    subject_id: uuid.UUID | None,
    payload: dict[str, Any],
) -> uuid.UUID:
    """An event about a job (or another subject). A job's own webhook endpoint is copied
    onto the event now, so it is still routed there if the job is gone at fan-out."""
    endpoint = None
    if subject_id is not None and event_type.startswith("job."):
        endpoint = conn.execute(
            select(jobs.c.webhook_endpoint_id).where(jobs.c.tenant_id == tenant.tenant_id, jobs.c.id == subject_id)
        ).scalar_one_or_none()
    return write(conn, tenant, NewEvent(event_type, subject_id, payload, endpoint))


@dataclass(frozen=True, slots=True)
class PendingEvent:
    id: uuid.UUID
    tenant_id: uuid.UUID


@cross_tenant
def pending(conn: Connection, limit: int = 100) -> list[PendingEvent]:
    """Undispatched events of every active tenant, oldest first
    (``ix_outbox_events_undispatched``). Those of a suspended tenant wait, and take no place
    of the batch meanwhile; those of a tenant being deleted go with it."""
    stmt = (
        select(outbox_events.c.id, outbox_events.c.tenant_id)
        .where(outbox_events.c.dispatched_at.is_(None), tenant_active(outbox_events.c.tenant_id))
        .order_by(outbox_events.c.id)
        .limit(limit)
    )
    return all_rows(conn, stmt, PendingEvent)


@tenant_scoped
def take(conn: Connection, tenant: TenantContext, event_id: uuid.UUID) -> OutboxEventRow | None:
    """The event, locked for this transaction, while it is undispatched; None when it was
    dispatched meanwhile or another transaction holds it."""
    stmt = (
        select(outbox_events)
        .where(
            outbox_events.c.tenant_id == tenant.tenant_id,
            outbox_events.c.id == event_id,
            outbox_events.c.dispatched_at.is_(None),
        )
        .with_for_update(skip_locked=True)
    )
    return one_or_none(conn, stmt, OutboxEventRow)


@tenant_scoped
def mark_dispatched(conn: Connection, tenant: TenantContext, event_id: uuid.UUID) -> bool:
    stmt = (
        update(outbox_events)
        .where(
            outbox_events.c.tenant_id == tenant.tenant_id,
            outbox_events.c.id == event_id,
            outbox_events.c.dispatched_at.is_(None),
        )
        .values(dispatched_at=utcnow())
    )
    return changed(conn.execute(stmt))


@cross_tenant
def prune(conn: Connection, older_than: datetime, batch: int = 1000) -> int:
    """Delete up to ``batch`` dispatched events of every tenant made before ``older_than``."""
    old = (
        select(outbox_events.c.id)
        .where(outbox_events.c.id < time_bound(older_than, after=False), outbox_events.c.dispatched_at.is_not(None))
        .limit(batch)
    )
    return conn.execute(delete(outbox_events).where(outbox_events.c.id.in_(old.scalar_subquery()))).rowcount

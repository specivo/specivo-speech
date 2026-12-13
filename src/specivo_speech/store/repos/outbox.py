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

from sqlalchemy import ColumnElement, Connection, delete, func, insert, select, update

from specivo_speech.core.ids import new_id, time_bound
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import changed, identity, one_or_none, tenant_active, tenant_suspended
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


def _waiting_tenants(conn: Connection, limit: int) -> list[uuid.UUID]:
    """Up to ``limit`` active tenants with undispatched events, the one with the oldest first.

    Steps through ``ix_outbox_events_undispatched`` (tenant, id) from the oldest event of one
    tenant to that of the next, so it reads one or two entries per tenant with such events,
    however many a tenant has."""

    def step(after: ColumnElement[uuid.UUID] | None) -> ColumnElement[uuid.UUID]:
        event = outbox_events.alias()
        stmt = select(event.c.id).where(event.c.dispatched_at.is_(None))
        if after is not None:
            stmt = stmt.where(event.c.tenant_id > after)
        return stmt.order_by(event.c.tenant_id, event.c.id).limit(1).correlate_except(event).scalar_subquery()

    first, following = outbox_events.alias("first"), outbox_events.alias("following")
    oldest = select(first.c.tenant_id, first.c.id).where(first.c.id == step(None)).cte("oldest", recursive=True)
    oldest = oldest.union_all(
        select(following.c.tenant_id, following.c.id).join(oldest, following.c.id == step(oldest.c.tenant_id))
    )
    stmt = select(oldest.c.tenant_id).where(tenant_active(oldest.c.tenant_id)).order_by(oldest.c.id).limit(limit)
    return list(conn.execute(stmt).scalars())


def _oldest_of(conn: Connection, tenant_id: uuid.UUID, limit: int) -> list[uuid.UUID]:
    """The tenant's oldest undispatched events."""
    # A range of one tenant, not an equality: with that, PostgreSQL may walk the primary key,
    # through every other tenant's backlog, to find this one's newer events.
    own = outbox_events.c.tenant_id.between(tenant_id, tenant_id)
    stmt = (
        select(outbox_events.c.id)
        .where(own, outbox_events.c.dispatched_at.is_(None))
        .order_by(outbox_events.c.tenant_id, outbox_events.c.id)
        .limit(limit)
    )
    return list(conn.execute(stmt).scalars())


@cross_tenant
def pending(conn: Connection, limit: int = 100) -> list[PendingEvent]:
    """Up to ``limit`` undispatched events of active tenants, in turns: the oldest of each
    tenant, then the second of each, and so on. So a tenant with a long backlog (one just
    activated) takes the places the others leave, never theirs, and each tenant's own events
    keep their order. Those of a suspended tenant wait; those of a tenant being deleted go
    with it."""
    tenants = _waiting_tenants(conn, limit)
    # Every tenant here has one event at least, so no tenant can get more places than this.
    most = limit - len(tenants) + 1
    turns = [
        (turn, event_id, tenant_id)
        for tenant_id in tenants
        for turn, event_id in enumerate(_oldest_of(conn, tenant_id, most))
    ]
    return [PendingEvent(event_id, tenant_id) for _, event_id, tenant_id in sorted(turns)[:limit]]


@cross_tenant
def count_suspended(conn: Connection, cap: int = 100_000) -> int:
    """Undispatched events that wait for their suspended tenant's activation, counted up to
    ``cap``."""
    mine = outbox_events.c.dispatched_at.is_(None), tenant_suspended(outbox_events.c.tenant_id)
    waiting = select(outbox_events.c.id).where(*mine).limit(cap).subquery()
    return int(conn.execute(select(func.count()).select_from(waiting)).scalar_one())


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

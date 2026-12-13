"""Webhook deliveries: one row per event and endpoint, with its attempts.

A delivery is ``pending`` until an attempt gets a 2xx (``succeeded``) or the retry
schedule runs out (``failed``). Like a job, an attempt holds a lease: the claim sets
``lease_token`` and ``lease_expires_at`` and moves ``next_attempt_at`` to the end of the
lease, so a delivery whose housekeeper died is due again when the lease runs out; every
write of an attempt's outcome is conditional on the token. The claim counts the attempt
(``attempts``), so one whose housekeeper died counts too; a delivery due again with all its
attempts used is closed (``close_spent``), never claimed. ``lease_expires_at`` has no
index (the store's rule for lease columns): the claim reads ``ix_webhook_deliveries_due``
and counts an endpoint's attempts in flight through its endpoint index.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Connection,
    Select,
    and_,
    case,
    delete,
    func,
    insert,
    select,
    tuple_,
    update,
)

from specivo_speech.core.ids import new_id, time_bound
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import (
    all_rows,
    changed,
    identity,
    one,
    one_or_none,
    tenant_active,
    tenant_suspended,
)
from specivo_speech.store.rows import WebhookDeliveryRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import jobs, tenants, webhook_deliveries, webhook_endpoints
from specivo_speech.store.types import utc_after, utcnow

_D = webhook_deliveries
_E = webhook_endpoints
_PENDING = "pending"
# What a delivery ends with whose last attempt never reported: the deployment's fault.
INTERNAL_ERROR = "internal_error"


@dataclass(frozen=True, slots=True)
class NewDelivery:
    endpoint_id: uuid.UUID
    event_id: uuid.UUID
    event_type: str
    subject_id: uuid.UUID | None
    body: str
    redelivery_of: uuid.UUID | None = None


@tenant_scoped
def add(conn: Connection, tenant: TenantContext, new: NewDelivery) -> WebhookDeliveryRow:
    stmt = (
        insert(_D)
        .values(
            **identity(new_id()),
            tenant_id=tenant.tenant_id,
            endpoint_id=new.endpoint_id,
            event_id=new.event_id,
            event_type=new.event_type,
            subject_id=new.subject_id,
            body=new.body,
            redelivery_of=new.redelivery_of,
        )
        .returning(*_D.c)
    )
    return one(conn, stmt, WebhookDeliveryRow)


@tenant_scoped
def get(conn: Connection, tenant: TenantContext, delivery_id: uuid.UUID) -> WebhookDeliveryRow | None:
    stmt = select(_D).where(_D.c.tenant_id == tenant.tenant_id, _D.c.id == delivery_id)
    return one_or_none(conn, stmt, WebhookDeliveryRow)


@dataclass(frozen=True, slots=True)
class DeliveryFilter:
    endpoint_id: uuid.UUID | None = None
    subject_id: uuid.UUID | None = None
    status: str | None = None


@tenant_scoped
def page(
    conn: Connection, tenant: TenantContext, where: DeliveryFilter, *, before: uuid.UUID | None, limit: int
) -> list[WebhookDeliveryRow]:
    """Newest first, below ``before``."""
    conditions = [_D.c.tenant_id == tenant.tenant_id]
    if before is not None:
        conditions.append(_D.c.id < before)
    if where.endpoint_id is not None:
        conditions.append(_D.c.endpoint_id == where.endpoint_id)
    if where.subject_id is not None:
        conditions.append(_D.c.subject_id == where.subject_id)
    if where.status is not None:
        conditions.append(_D.c.status == where.status)
    stmt = select(_D).where(*conditions).order_by(_D.c.id.desc()).limit(limit)
    return all_rows(conn, stmt, WebhookDeliveryRow)


# -- the housekeeper's side ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Claimed:
    """A delivery claimed for one attempt, with what sending it needs."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    endpoint_id: uuid.UUID
    event_id: uuid.UUID
    event_type: str
    body: str
    attempt: int  # this attempt's number, from 1
    lease_token: uuid.UUID
    url: str
    secret: str  # sealed
    previous_secret: str | None  # sealed; only while it is still valid
    # The tenant's ``tenants.policy`` (its own egress allowance, ``net.egress``).
    tenant_policy: dict[str, Any] | None = None
    # The trace of the job the event is about (``jobs.trace_parent``); None: no trace, no job.
    trace_parent: str | None = None


@dataclass(frozen=True, slots=True)
class ClaimLimits:
    batch: int
    per_endpoint: int
    lease_secs: float
    max_attempts: int  # a delivery that had as many is closed, not claimed
    # Fairness inside one housekeeper: attempts a tenant may have running there, and those
    # it has running now.
    per_tenant: int = 1_000_000
    busy_tenants: Counter[uuid.UUID] = field(default_factory=Counter)


_Endpoint = tuple[uuid.UUID, uuid.UUID]  # (tenant_id, endpoint_id)


def _served(stmt: Select) -> Select:
    """``stmt`` over the due pending deliveries of enabled endpoints of active tenants."""
    return stmt.join(_E, and_(_E.c.tenant_id == _D.c.tenant_id, _E.c.id == _D.c.endpoint_id)).where(
        _D.c.status == _PENDING,
        _D.c.next_attempt_at <= utcnow(),
        _E.c.enabled.is_(True),
        tenant_active(_E.c.tenant_id),
    )


@dataclass(frozen=True, slots=True)
class Spent:
    """A delivery closed because it was due with all its attempts used."""

    id: uuid.UUID
    attempts: int
    last_error: str


@cross_tenant
def close_spent(conn: Connection, max_attempts: int, batch: int) -> list[Spent]:
    """Fail up to ``batch`` due deliveries that have had ``max_attempts`` attempts: the last
    one never reported (``internal_error``: not the receiver's doing, so its endpoint's health
    is not touched), or the schedule was shortened meanwhile (its last error stays). Those of
    a disabled endpoint or a suspended tenant wait, as for the claim; rows another housekeeper
    holds are skipped."""
    due = (
        _served(select(_D.c.id))
        .where(_D.c.attempts >= max_attempts)
        .order_by(_D.c.next_attempt_at)
        .limit(batch)
        .with_for_update(of=_D, skip_locked=True)
    )
    ids = list(conn.execute(due).scalars())
    if not ids:
        return []
    reported = _D.c.lease_token.is_(None)
    stmt = (
        update(_D)
        .where(_D.c.id.in_(ids))
        .values(
            status="failed",
            last_error=case((reported, func.coalesce(_D.c.last_error, INTERNAL_ERROR)), else_=INTERNAL_ERROR),
            last_status_code=case((reported, _D.c.last_status_code), else_=None),
            last_response=case((reported, _D.c.last_response), else_=None),
            lease_token=None,
            lease_expires_at=None,
            updated_at=utcnow(),
        )
        .returning(_D.c.id, _D.c.attempts, _D.c.last_error)
    )
    return all_rows(conn, stmt, Spent)


def _due(conn: Connection, scan: int, limits: ClaimLimits) -> list[tuple[uuid.UUID, uuid.UUID, uuid.UUID]]:
    """Due pending deliveries of enabled endpoints of active tenants, oldest due first, locked
    (skipping those another housekeeper holds). Those of a suspended tenant stay pending and
    due, with the attempts they had; those of a tenant being deleted go with it; those with no
    attempt left are ``close_spent``'s. At most ``per_endpoint`` of each endpoint are looked
    at, so one endpoint's backlog never fills the window and hides the others."""
    rank = (
        func.row_number()
        .over(partition_by=(_D.c.tenant_id, _D.c.endpoint_id), order_by=(_D.c.next_attempt_at, _D.c.id))
        .label("rank")
    )
    candidates = _served(select(_D.c.id, rank)).where(_D.c.attempts < limits.max_attempts).subquery()
    firsts = select(candidates.c.id).where(candidates.c.rank <= limits.per_endpoint)
    stmt = (
        select(_D.c.id, _D.c.tenant_id, _D.c.endpoint_id)
        .where(_D.c.id.in_(firsts), _D.c.status == _PENDING, _D.c.next_attempt_at <= utcnow())
        .order_by(_D.c.next_attempt_at)
        .limit(scan)
        .with_for_update(skip_locked=True)
    )
    return [(r.id, r.tenant_id, r.endpoint_id) for r in conn.execute(stmt)]


def _lock_endpoints(conn: Connection, keys: set[_Endpoint]) -> set[_Endpoint]:
    """Lock the endpoints for the rest of the claim, so two housekeepers never count the
    same endpoint's attempts at once; one held elsewhere is skipped this round."""
    stmt = (
        select(_E.c.tenant_id, _E.c.id)
        .where(tuple_(_E.c.tenant_id, _E.c.id).in_(sorted(keys)))
        # FOR NO KEY UPDATE: serialises claims, yet lets the fan-out's foreign-key checks through.
        .with_for_update(skip_locked=True, key_share=True)
    )
    return {(r.tenant_id, r.id) for r in conn.execute(stmt)}


def _in_flight(conn: Connection, keys: set[_Endpoint]) -> Counter[_Endpoint]:
    stmt = (
        select(_D.c.tenant_id, _D.c.endpoint_id, func.count())
        .where(
            tuple_(_D.c.tenant_id, _D.c.endpoint_id).in_(sorted(keys)),
            _D.c.status == _PENDING,
            _D.c.lease_expires_at > utcnow(),
        )
        .group_by(_D.c.tenant_id, _D.c.endpoint_id)
    )
    return Counter({(r[0], r[1]): r[2] for r in conn.execute(stmt)})


def _choose(
    due: list[tuple[uuid.UUID, uuid.UUID, uuid.UUID]],
    free: set[_Endpoint],
    busy: Counter[_Endpoint],
    limits: ClaimLimits,
) -> list[uuid.UUID]:
    chosen: list[uuid.UUID] = []
    tenants = Counter(limits.busy_tenants)
    for delivery_id, tenant_id, endpoint_id in due:
        key = (tenant_id, endpoint_id)
        if len(chosen) >= limits.batch:
            break
        if key in free and busy[key] < limits.per_endpoint and tenants[tenant_id] < limits.per_tenant:
            busy[key] += 1
            tenants[tenant_id] += 1
            chosen.append(delivery_id)
    return chosen


@cross_tenant
def claim_due(conn: Connection, limits: ClaimLimits) -> list[Claimed]:
    """Claim up to ``limits.batch`` due deliveries of every tenant, at most
    ``limits.per_endpoint`` in flight per endpoint (counting those other housekeepers run),
    and count the attempt."""
    due = _due(conn, scan=limits.batch * 4, limits=limits)
    if not due:
        return []
    keys = {(t, e) for _, t, e in due}
    free = _lock_endpoints(conn, keys)
    chosen = _choose(due, free, _in_flight(conn, free) if free else Counter(), limits)
    if not chosen:
        return []
    token = new_id()
    conn.execute(
        update(_D)
        .where(_D.c.id.in_(chosen))
        .values(
            attempts=_D.c.attempts + 1,
            last_attempt_at=utcnow(),
            lease_token=token,
            lease_expires_at=utc_after(limits.lease_secs),
            next_attempt_at=utc_after(limits.lease_secs),
        )
    )
    previous_valid = and_(_E.c.previous_secret.is_not(None), _E.c.previous_secret_expires_at > utcnow())
    stmt = (
        select(
            _D.c.id,
            _D.c.tenant_id,
            _D.c.endpoint_id,
            _D.c.event_id,
            _D.c.event_type,
            _D.c.body,
            _D.c.attempts.label("attempt"),
            _E.c.url,
            _E.c.secret,
            case((previous_valid, _E.c.previous_secret), else_=None).label("previous_secret"),
            tenants.c.policy.label("tenant_policy"),
            jobs.c.trace_parent,
        )
        .join(_E, and_(_E.c.tenant_id == _D.c.tenant_id, _E.c.id == _D.c.endpoint_id))
        .join(tenants, tenants.c.id == _D.c.tenant_id)
        .outerjoin(jobs, and_(jobs.c.tenant_id == _D.c.tenant_id, jobs.c.id == _D.c.subject_id))
        .where(_D.c.id.in_(chosen))
        .order_by(_D.c.id)
    )
    rows = conn.execute(stmt).mappings().all()
    return [Claimed(lease_token=token, **row) for row in rows]


@dataclass(frozen=True, slots=True)
class Outcome:
    """One attempt's result. ``retry_in``: seconds to the next attempt after a failure;
    None after a failure ends the delivery ``failed``."""

    ok: bool
    status_code: int | None
    error: str | None
    response: str | None
    retry_in: float | None = None


@tenant_scoped
def finish(
    conn: Connection, tenant: TenantContext, delivery_id: uuid.UUID, *, lease_token: uuid.UUID, outcome: Outcome
) -> bool:
    """Record an attempt's outcome (the claim counted it); False when the lease was lost
    (another housekeeper took it)."""
    values: dict[str, object] = {
        "lease_token": None,
        "lease_expires_at": None,
        "last_attempt_at": utcnow(),
        "last_status_code": outcome.status_code,
        "last_error": outcome.error,
        "last_response": outcome.response,
        "updated_at": utcnow(),
    }
    if outcome.ok:
        values |= {"status": "succeeded", "delivered_at": utcnow()}
    elif outcome.retry_in is None:
        values["status"] = "failed"
    else:
        values["next_attempt_at"] = utc_after(outcome.retry_in)
    stmt = (
        update(_D)
        .where(
            _D.c.tenant_id == tenant.tenant_id,
            _D.c.id == delivery_id,
            _D.c.lease_token == lease_token,
            _D.c.status == _PENDING,
        )
        .values(**values)
    )
    return changed(conn.execute(stmt))


@cross_tenant
def prune(conn: Connection, older_than: datetime, batch: int = 1000) -> int:
    """Delete up to ``batch`` finished deliveries of every tenant made before
    ``older_than`` (by their UUID v7 id). Pending ones (of a turned-off endpoint) stay."""
    old = select(_D.c.id).where(_D.c.id < time_bound(older_than, after=False), _D.c.status != _PENDING).limit(batch)
    return conn.execute(delete(_D).where(_D.c.id.in_(old.scalar_subquery()))).rowcount


def _count(conn: Connection, whose: ColumnElement[bool], cap: int) -> int:
    pending = select(_D.c.id).where(_D.c.status == _PENDING, whose).limit(cap).subquery()
    return int(conn.execute(select(func.count()).select_from(pending)).scalar_one())


@cross_tenant
def count_pending(conn: Connection, cap: int = 100_000) -> int:
    """Pending deliveries of every active tenant, counted up to ``cap``."""
    return _count(conn, tenant_active(_D.c.tenant_id), cap)


@cross_tenant
def count_suspended(conn: Connection, cap: int = 100_000) -> int:
    """Pending deliveries that wait for their suspended tenant's activation, counted up to
    ``cap``."""
    return _count(conn, tenant_suspended(_D.c.tenant_id), cap)

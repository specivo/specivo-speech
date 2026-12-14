"""Webhook endpoints of a tenant: a URL, the event types it receives, a sealed secret.

The secret columns hold sealed values only (``core.secrets``); this module never sees a
secret in clear. A tenant has at most a few endpoints (``WEBHOOK_MAX_ENDPOINTS_PER_TENANT``),
so the lists read them all.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, delete, func, insert, select, update

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import RowLock, all_rows, changed, identity, locked, one, one_or_none
from specivo_speech.store.rows import WebhookEndpointRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import tenants, webhook_endpoints
from specivo_speech.store.types import utc_after, utcnow

_T = webhook_endpoints


def _own(tenant: TenantContext, endpoint_id: uuid.UUID) -> tuple[Any, Any]:
    return _T.c.tenant_id == tenant.tenant_id, _T.c.id == endpoint_id


@dataclass(frozen=True, slots=True)
class NewEndpoint:
    id: uuid.UUID
    url: str
    description: str | None
    events: list[str]
    secret: str  # sealed
    is_default: bool = False


@tenant_scoped
def create(conn: Connection, tenant: TenantContext, new: NewEndpoint) -> WebhookEndpointRow:
    stmt = (
        insert(_T)
        .values(
            **identity(new.id),
            tenant_id=tenant.tenant_id,
            url=new.url,
            description=new.description,
            events=new.events,
            secret=new.secret,
            is_default=new.is_default,
        )
        .returning(*_T.c)
    )
    return one(conn, stmt, WebhookEndpointRow)


@tenant_scoped
def get(
    conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID, lock: RowLock = None
) -> WebhookEndpointRow | None:
    return one_or_none(conn, locked(select(_T).where(*_own(tenant, endpoint_id)), lock), WebhookEndpointRow)


@tenant_scoped
def list_for_tenant(conn: Connection, tenant: TenantContext) -> list[WebhookEndpointRow]:
    """Newest first."""
    stmt = select(_T).where(_T.c.tenant_id == tenant.tenant_id).order_by(_T.c.id.desc())
    return all_rows(conn, stmt, WebhookEndpointRow)


@tenant_scoped
def count(conn: Connection, tenant: TenantContext) -> int:
    return conn.execute(select(func.count()).select_from(_T).where(_T.c.tenant_id == tenant.tenant_id)).scalar_one()


# The columns a client may change (PATCH); the service checks the values.
CHANGEABLE = frozenset({"url", "description", "events", "enabled", "disabled_reason", "failing_since", "is_default"})


@tenant_scoped
def clear_default(conn: Connection, tenant: TenantContext, *, keep: uuid.UUID | None = None) -> int:
    """No endpoint of the tenant is its default any more (but ``keep``); call before making
    another one the default, with the tenant's row locked."""
    stmt = update(_T).where(_T.c.tenant_id == tenant.tenant_id, _T.c.is_default.is_(True))
    if keep is not None:
        stmt = stmt.where(_T.c.id != keep)
    return conn.execute(stmt.values(is_default=False, updated_at=utcnow())).rowcount


@tenant_scoped
def update_fields(
    conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID, changes: dict[str, Any]
) -> WebhookEndpointRow | None:
    unknown = set(changes) - CHANGEABLE
    if unknown:
        raise ValueError(f"not changeable: {sorted(unknown)}")
    stmt = update(_T).where(*_own(tenant, endpoint_id)).values(**changes, updated_at=utcnow()).returning(*_T.c)
    return one_or_none(conn, stmt, WebhookEndpointRow)


@tenant_scoped
def delete_endpoint(conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID) -> bool:
    """Delete it and (by the cascade) its deliveries."""
    return changed(conn.execute(delete(_T).where(*_own(tenant, endpoint_id))))


@dataclass(frozen=True, slots=True)
class Rotation:
    secret: str  # the new one, sealed
    previous: str | None  # the one it replaces, sealed; None: it is not kept
    keep_secs: float  # how long ``previous`` still signs


@tenant_scoped
def rotate_secret(
    conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID, rotation: Rotation
) -> WebhookEndpointRow | None:
    stmt = (
        update(_T)
        .where(*_own(tenant, endpoint_id))
        .values(
            secret=rotation.secret,
            previous_secret=rotation.previous,
            previous_secret_expires_at=utc_after(rotation.keep_secs) if rotation.previous is not None else None,
            updated_at=utcnow(),
        )
        .returning(*_T.c)
    )
    return one_or_none(conn, stmt, WebhookEndpointRow)


def _receives(row: WebhookEndpointRow, event_type: str, happened_at: datetime) -> bool:
    return row.enabled and event_type in (row.events or []) and row.created_at <= happened_at


@tenant_scoped
def targets(
    conn: Connection, tenant: TenantContext, event_type: str, happened_at: datetime, named: uuid.UUID | None = None
) -> list[WebhookEndpointRow]:
    """The endpoints an event goes to: the one it names (``named``: the job's endpoint),
    else the tenant's default endpoint when it subscribes to ``event_type`` (even while
    disabled: turning it off stops its events), else every endpoint (a default without
    the type does not swallow it); of those, the ones that are enabled, receive the type
    and existed when it happened (an endpoint never gets events from before it was
    registered). A named endpoint that is gone gets the event alone: nothing is sent."""
    stmt = select(_T).where(_T.c.tenant_id == tenant.tenant_id).order_by(_T.c.id)
    rows = all_rows(conn, stmt, WebhookEndpointRow)
    if named is not None:
        rows = [r for r in rows if r.id == named]
    else:
        rows = [r for r in rows if r.is_default and event_type in (r.events or [])] or rows
    return [r for r in rows if _receives(r, event_type, happened_at)]


@cross_tenant
def tenants_receiving(conn: Connection, event_type: str) -> list[uuid.UUID]:
    """Active tenants with at least one enabled endpoint that receives ``event_type`` (a
    tenant has a few endpoints, a deployment few tenants: the filter on the type is in
    Python, portable over the JSON column)."""
    stmt = (
        select(_T.c.tenant_id, _T.c.events)
        .join(tenants, tenants.c.id == _T.c.tenant_id)
        .where(_T.c.enabled.is_(True), tenants.c.status == "active")
    )
    return sorted({r.tenant_id for r in conn.execute(stmt) if event_type in (r.events or [])}, key=str)


@tenant_scoped
def revoke_previous_secret(
    conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID
) -> WebhookEndpointRow | None:
    """The previous secret stops signing now; None when there is none (or no endpoint)."""
    stmt = (
        update(_T)
        .where(*_own(tenant, endpoint_id), _T.c.previous_secret.is_not(None))
        .values(previous_secret=None, previous_secret_expires_at=None, updated_at=utcnow())
        .returning(*_T.c)
    )
    return one_or_none(conn, stmt, WebhookEndpointRow)


@dataclass(frozen=True, slots=True)
class Health:
    """What an attempt's outcome did to its endpoint."""

    disabled: bool


@cross_tenant
def forget_failures(conn: Connection, tenant_id: uuid.UUID) -> int:
    """Clear ``failing_since`` of the tenant's endpoints, when it is activated again: nothing
    was sent while it was suspended, so that time says nothing about its receivers, and the
    first failure after it must not turn an endpoint off. Returns how many had one."""
    stmt = update(_T).where(_T.c.tenant_id == tenant_id, _T.c.failing_since.is_not(None)).values(failing_since=None)
    return conn.execute(stmt).rowcount


@tenant_scoped
def record_health(
    conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID, *, ok: bool, disable_after_secs: float
) -> Health:
    """A success clears ``failing_since``. A failure starts it (when unset); a failure
    while it is older than ``disable_after_secs`` turns the endpoint off (``failing``)."""
    own = _own(tenant, endpoint_id)
    if ok:
        conn.execute(update(_T).where(*own, _T.c.failing_since.is_not(None)).values(failing_since=None))
        return Health(disabled=False)
    conn.execute(update(_T).where(*own, _T.c.failing_since.is_(None)).values(failing_since=utcnow()))
    stmt = (
        update(_T)
        .where(*own, _T.c.enabled.is_(True), _T.c.failing_since < utc_after(-disable_after_secs))
        .values(enabled=False, disabled_reason="failing", updated_at=utcnow())
    )
    return Health(disabled=changed(conn.execute(stmt)))

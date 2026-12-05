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
from specivo_speech.store.scope import tenant_scoped
from specivo_speech.store.tables import webhook_endpoints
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
CHANGEABLE = frozenset({"url", "description", "events", "enabled", "disabled_reason", "failing_since"})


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


@tenant_scoped
def subscribed(
    conn: Connection, tenant: TenantContext, event_type: str, happened_at: datetime
) -> list[WebhookEndpointRow]:
    """The tenant's enabled endpoints that receive ``event_type`` and existed when it
    happened (an endpoint never gets events from before it was registered)."""
    stmt = select(_T).where(_T.c.tenant_id == tenant.tenant_id, _T.c.enabled.is_(True)).order_by(_T.c.id)
    rows = all_rows(conn, stmt, WebhookEndpointRow)
    return [r for r in rows if event_type in (r.events or []) and r.created_at <= happened_at]


@dataclass(frozen=True, slots=True)
class Health:
    """What an attempt's outcome did to its endpoint."""

    disabled: bool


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

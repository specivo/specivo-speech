"""Tenants. The table holds no tenant data of its own: most functions are cross-tenant."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, insert, select, update

from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos import parking, webhook_endpoints
from specivo_speech.store.repos._rows import all_rows, changed, identity, one, one_or_none
from specivo_speech.store.rows import TenantRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import tenants
from specivo_speech.store.types import utcnow

_SETTABLE_STATUSES = ("active", "suspended")


@cross_tenant
def create(conn: Connection, *, name: str, default_language: str | None = None) -> TenantRow:
    values = {**identity(new_id()), "name": name, "default_language": default_language}
    stmt = insert(tenants).values(**values).returning(*tenants.c)
    return one(conn, stmt, TenantRow)


@cross_tenant
def get(conn: Connection, tenant_id: uuid.UUID) -> TenantRow | None:
    return one_or_none(conn, select(tenants).where(tenants.c.id == tenant_id), TenantRow)


@cross_tenant
def get_by_name(conn: Connection, name: str) -> TenantRow | None:
    stmt = select(tenants).where(tenants.c.name == name, tenants.c.status != "deleted")
    return one_or_none(conn, stmt, TenantRow)


@cross_tenant
def list_all(conn: Connection) -> list[TenantRow]:
    stmt = select(tenants).where(tenants.c.status != "deleted").order_by(tenants.c.name)
    return all_rows(conn, stmt, TenantRow)


@cross_tenant
def set_status(conn: Connection, tenant_id: uuid.UUID, status: str) -> bool:
    """Suspend or reactivate a tenant: its keys stop or start working at once, and its queued
    jobs are parked or returned to the queue (``parking``) in the same transaction. Its webhook
    deliveries and events wait while it is suspended (``outbox.pending``,
    ``webhook_deliveries.claim_due``); the time it was suspended does not count as a time its
    receivers failed (``webhook_endpoints.forget_failures``).

    The row is locked ``FOR NO KEY UPDATE``, as the UPDATE locks it: inserts that reference the
    tenant go on. Blocking them would deadlock with a cancel, which holds its job's row (that
    ``parking.park`` waits for) when it inserts its event."""
    if status not in _SETTABLE_STATUSES:
        raise ValueError(f"status must be one of {', '.join(_SETTABLE_STATUSES)}")
    own = select(tenants).where(tenants.c.id == tenant_id)
    before = one_or_none(conn, own.with_for_update(key_share=True), TenantRow)
    stmt = (
        update(tenants)
        .where(tenants.c.id == tenant_id, tenants.c.status.in_(_SETTABLE_STATUSES))
        .values(status=status, updated_at=utcnow())
    )
    if not changed(conn.execute(stmt)):
        return False
    # The UPDATE holds the tenant's row, which every submit and retry locks first.
    if status == "active":
        parking.unpark(conn, tenant_id)
        if before is not None and before.status == "suspended":
            webhook_endpoints.forget_failures(conn, tenant_id)
    else:
        parking.park(conn, tenant_id)
    return True


@cross_tenant
def set_quota(conn: Connection, tenant_id: uuid.UUID, name: str, value: Any) -> bool:
    """Set one quota (``core.quotas``) of a tenant; None removes it (its default applies)."""
    row = get(conn, tenant_id)
    if row is None or row.status == "deleted":
        return False
    quotas = {k: v for k, v in row.quotas.items() if k != name}
    if value is not None:
        quotas[name] = value
    stmt = update(tenants).where(tenants.c.id == tenant_id).values(quotas=quotas, updated_at=utcnow())
    return changed(conn.execute(stmt))


@cross_tenant
def set_retention(conn: Connection, tenant_id: uuid.UUID, kind: str, value: int | None) -> bool:
    """Set one retention period of a tenant (``core.retention``; checked by the caller);
    None removes it (the deployment's default applies)."""
    row = get(conn, tenant_id)
    if row is None or row.status == "deleted":
        return False
    retention = {k: v for k, v in row.retention.items() if k != kind}
    if value is not None:
        retention[kind] = value
    stmt = update(tenants).where(tenants.c.id == tenant_id).values(retention=retention, updated_at=utcnow())
    return changed(conn.execute(stmt))


@cross_tenant
def set_policy(conn: Connection, tenant_id: uuid.UUID, name: str, value: Any) -> bool:
    """Set one entry of a tenant's ``policy`` (e.g. its egress allowance, checked by the
    caller); None removes it (the deployment's default applies). The row is locked for
    the read and the write, so a concurrent change of another entry is not lost."""
    row = one_or_none(conn, select(tenants).where(tenants.c.id == tenant_id).with_for_update(), TenantRow)
    if row is None or row.status == "deleted":
        return False
    policy = {k: v for k, v in row.policy.items() if k != name}
    if value is not None:
        policy[name] = value
    stmt = update(tenants).where(tenants.c.id == tenant_id).values(policy=policy, updated_at=utcnow())
    return changed(conn.execute(stmt))


@cross_tenant
def mark_deleting(conn: Connection, tenant_id: uuid.UUID) -> bool:
    """Start a purge: the tenant's keys stop at once and its queued jobs are no longer
    claimed; the housekeeper deletes its data, then ``mark_deleted``."""
    stmt = (
        update(tenants)
        .where(tenants.c.id == tenant_id, tenants.c.status.in_(_SETTABLE_STATUSES))
        .values(status="deleting", updated_at=utcnow())
    )
    return changed(conn.execute(stmt))


@cross_tenant
def deleting(conn: Connection) -> list[uuid.UUID]:
    """The tenants being purged."""
    stmt = select(tenants.c.id).where(tenants.c.status == "deleting").order_by(tenants.c.updated_at)
    return [uuid.UUID(str(i)) for i in conn.execute(stmt).scalars()]


@dataclass(frozen=True)
class Purged:
    id: uuid.UUID
    purged_at: datetime


@cross_tenant
def unsettled(conn: Connection) -> list[Purged]:
    """Purged tenants still to be checked for rows of requests that were already past
    their key check when the purge began (``purge_settled`` false)."""
    stmt = (
        select(tenants.c.id, tenants.c.updated_at.label("purged_at"))
        .where(tenants.c.status == "deleted", tenants.c.purge_settled.is_(False))
        .order_by(tenants.c.updated_at)
    )
    return all_rows(conn, stmt, Purged)


@cross_tenant
def settle(conn: Connection, tenant_id: uuid.UUID) -> bool:
    """No more checks of this purged tenant (one ran long enough after the purge)."""
    stmt = (
        update(tenants)
        .where(tenants.c.id == tenant_id, tenants.c.status == "deleted")
        .values(purge_settled=True)  # updated_at stays: it is the purge's time
    )
    return changed(conn.execute(stmt))


@cross_tenant
def lock_deleted(conn: Connection, tenant_id: uuid.UUID) -> bool:
    """Lock a purged tenant's row for a second pass over leftovers."""
    stmt = select(tenants.c.id).where(tenants.c.id == tenant_id, tenants.c.status == "deleted").with_for_update()
    return conn.execute(stmt).first() is not None


@cross_tenant
def lock_deleting(conn: Connection, tenant_id: uuid.UUID) -> bool:
    """Lock the tenant's row while it is being purged (False: not ``deleting`` any more:
    another housekeeper finished the purge)."""
    stmt = select(tenants.c.id).where(tenants.c.id == tenant_id, tenants.c.status == "deleting").with_for_update()
    return conn.execute(stmt).first() is not None


@cross_tenant
def mark_deleted(conn: Connection, tenant_id: uuid.UUID) -> bool:
    """Turn a purged tenant into a scrubbed tombstone (the row stays for usage and audit).

    The name becomes ``deleted-<id>`` (free for reuse), policy, quotas and retention are
    cleared. The purge job deletes the tenant's data before calling this.
    """
    stmt = (
        update(tenants)
        .where(tenants.c.id == tenant_id, tenants.c.status == "deleting")
        .values(
            status="deleted",
            name=f"deleted-{tenant_id}",
            policy={},
            quotas={},
            retention={},
            default_language=None,
            updated_at=utcnow(),
        )
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def get_own(conn: Connection, tenant: TenantContext, *, lock: bool = False) -> TenantRow | None:
    """The caller's own tenant row (defaults such as ``default_language``, quotas).
    ``lock``: ``FOR NO KEY UPDATE`` until the transaction ends, so the tenant's admissions
    (``api.v1.services.admission``) run one after the other and count exactly; it does not
    block inserts that reference the tenant (they take ``FOR KEY SHARE``) or the claim."""
    stmt = select(tenants).where(tenants.c.id == tenant.tenant_id)
    if lock:
        stmt = stmt.with_for_update(key_share=True)
    return one_or_none(conn, stmt, TenantRow)

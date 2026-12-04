"""Idempotency keys: one per tenant, operation and client key, for 24 hours.

A create that carries an ``Idempotency-Key`` first **claims** the key (``in_progress``
with a random ``lock_token`` and a short lock), then creates its resource and
**completes** the key in the same transaction, conditional on its token. A request that
finds the key ``in_progress`` with a live lock waits (409); a lock that ran out (its
request died) may be **taken over**. A failed create **releases** the key, again only
with its own token, so a later retry starts afresh. Nothing of the response is stored:
a replay renders the resource as it is now.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Connection, delete, insert, or_, select, tuple_, update
from sqlalchemy.exc import IntegrityError

from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.repos._rows import changed, one_or_none
from specivo_speech.store.rows import from_row
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import idempotency_keys as keys
from specivo_speech.store.types import utc_after, utcnow


@dataclass(frozen=True, slots=True)
class IdempotencyRow:
    operation: str
    key: str
    request_hash: str
    state: str
    lock_token: uuid.UUID | None
    locked_until: datetime | None
    resource_type: str | None
    resource_id: uuid.UUID | None
    response_status: int | None
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class KeyRef:
    """An idempotency key of the tenant: the operation and the client's key."""

    operation: str
    key: str


@dataclass(frozen=True)
class NewClaim:
    request_hash: str
    lock_token: uuid.UUID
    lock_secs: float
    ttl_secs: float


@dataclass(frozen=True)
class Created:
    """What the request created (a replay renders this resource), and the request's
    fingerprint, known only now for an upload."""

    resource_type: str
    resource_id: uuid.UUID
    response_status: int
    request_hash: str


@dataclass(frozen=True)
class Claim:
    """The outcome of ``claim``: ``claimed`` (the key is ours now) or the row someone
    else holds (in progress or completed)."""

    claimed: bool
    row: IdempotencyRow


_COLUMNS = tuple(keys.c[f] for f in IdempotencyRow.__dataclass_fields__)


def _pk(tenant: TenantContext, ref: KeyRef) -> tuple:
    return (keys.c.tenant_id == tenant.tenant_id, keys.c.operation == ref.operation, keys.c.key == ref.key)


def _held_by(tenant: TenantContext, ref: KeyRef, lock_token: uuid.UUID) -> tuple:
    return (*_pk(tenant, ref), keys.c.state == "in_progress", keys.c.lock_token == lock_token)


@tenant_scoped
def get(conn: Connection, tenant: TenantContext, ref: KeyRef) -> IdempotencyRow | None:
    """The key as stored; an expired one counts as absent."""
    stmt = select(*_COLUMNS).where(*_pk(tenant, ref), keys.c.expires_at > utcnow())
    return one_or_none(conn, stmt, IdempotencyRow)


@tenant_scoped
def is_held(conn: Connection, tenant: TenantContext, ref: KeyRef) -> bool:
    """A request holds the key now: in progress with a live lock (by the database clock)."""
    stmt = select(keys.c.key).where(
        *_pk(tenant, ref),
        keys.c.expires_at > utcnow(),
        keys.c.state == "in_progress",
        keys.c.locked_until > utcnow(),
    )
    return conn.execute(stmt).first() is not None


@tenant_scoped
def claim(conn: Connection, tenant: TenantContext, ref: KeyRef, new: NewClaim) -> Claim:
    """Take the key for this request: insert it, or take over an expired key or one whose
    lock ran out. Otherwise return the row that holds it."""
    fresh = {
        "request_hash": new.request_hash,
        "state": "in_progress",
        "lock_token": new.lock_token,
        "locked_until": utc_after(new.lock_secs),
        "resource_type": None,
        "resource_id": None,
        "response_status": None,
        "created_at": utcnow(),
        "expires_at": utc_after(new.ttl_secs),
    }
    try:
        with conn.begin_nested():
            row = conn.execute(
                insert(keys)
                .values(tenant_id=tenant.tenant_id, operation=ref.operation, key=ref.key, **fresh)
                .returning(*_COLUMNS)
            ).first()
    except IntegrityError:
        row = None
    if row is None:
        stale = or_(
            keys.c.expires_at <= utcnow(),
            (keys.c.state == "in_progress") & (keys.c.locked_until <= utcnow()),
        )
        row = conn.execute(update(keys).where(*_pk(tenant, ref), stale).values(**fresh).returning(*_COLUMNS)).first()
    if row is not None:
        return Claim(True, from_row(IdempotencyRow, row._mapping))
    held = one_or_none(conn, select(*_COLUMNS).where(*_pk(tenant, ref)), IdempotencyRow)
    if held is None:  # deleted in between: the caller may simply try again
        raise LookupError("idempotency key vanished while claiming")
    return Claim(False, held)


@tenant_scoped
def extend_lock(
    conn: Connection, tenant: TenantContext, ref: KeyRef, *, lock_token: uuid.UUID, lock_secs: float
) -> bool:
    """Keep the lock of a long request (an upload streaming); False when no longer ours."""
    stmt = update(keys).where(*_held_by(tenant, ref, lock_token)).values(locked_until=utc_after(lock_secs))
    return changed(conn.execute(stmt))


@tenant_scoped
def complete(conn: Connection, tenant: TenantContext, ref: KeyRef, *, lock_token: uuid.UUID, created: Created) -> bool:
    """Record what the request created; call in the transaction that creates it. False
    when the key is no longer ours (the caller rolls back)."""
    stmt = (
        update(keys)
        .where(*_held_by(tenant, ref, lock_token))
        .values(
            state="completed",
            request_hash=created.request_hash,
            lock_token=None,
            locked_until=None,
            resource_type=created.resource_type,
            resource_id=created.resource_id,
            response_status=created.response_status,
        )
    )
    return changed(conn.execute(stmt))


@tenant_scoped
def release(conn: Connection, tenant: TenantContext, ref: KeyRef, *, lock_token: uuid.UUID) -> bool:
    """Free the key after a failed request, only while it is still ours and in progress."""
    return changed(conn.execute(delete(keys).where(*_held_by(tenant, ref, lock_token))))


@cross_tenant
def delete_expired(conn: Connection, limit: int) -> int:
    """Remove up to ``limit`` expired keys of any tenant (the housekeeping sweep)."""
    doomed = (
        select(keys.c.tenant_id, keys.c.operation, keys.c.key)
        .where(keys.c.expires_at <= utcnow())
        .order_by(keys.c.expires_at)
        .limit(limit)
    )
    stmt = delete(keys).where(tuple_(keys.c.tenant_id, keys.c.operation, keys.c.key).in_(doomed))
    return conn.execute(stmt).rowcount or 0

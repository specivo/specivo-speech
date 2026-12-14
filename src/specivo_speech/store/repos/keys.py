"""API keys of a tenant. Only a hash of each key is stored; the key is returned once."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection, and_, insert, or_, select, update
from sqlalchemy.exc import IntegrityError

from specivo_speech.core import keys as keygen
from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.errors import unique_violation
from specivo_speech.store.repos._rows import all_rows, changed, identity, one, one_or_none
from specivo_speech.store.rows import KeyAuth, KeyListing, KeyRow
from specivo_speech.store.scope import cross_tenant, tenant_scoped
from specivo_speech.store.tables import api_keys, tenants
from specivo_speech.store.types import utc_after, utcnow

# ``last_used_at`` changes at most this often per key.
LAST_USED_EVERY_SECS = 60

# ``KeyRow.used_recently``: the opposite of ``touch_last_used``'s condition at lookup time
# (the write runs a moment later and checks again).
_USED_RECENTLY = and_(
    api_keys.c.last_used_at.is_not(None), api_keys.c.last_used_at >= utc_after(-LAST_USED_EVERY_SECS)
).label("used_recently")

_KEY_COLUMNS = (
    api_keys.c.id,
    api_keys.c.tenant_id,
    api_keys.c.name,
    api_keys.c.prefix,
    api_keys.c.scopes,
    api_keys.c.local_only,
    api_keys.c.allowed_cidrs,
    api_keys.c.rate_limits,
    api_keys.c.expires_at,
    api_keys.c.created_at,
    api_keys.c.last_used_at,
    api_keys.c.revoked_at,
    api_keys.c.remote_allowed,
    _USED_RECENTLY,
)

# A new key whose 8-character prefix is taken is made again; after this many tries
# something is wrong with the random source.
_PREFIX_ATTEMPTS = 5


class PrefixCollision(RuntimeError):
    pass


@tenant_scoped
def create(
    conn: Connection,
    tenant: TenantContext,
    *,
    name: str,
    scopes: list[str],
    expires_in_secs: float | None = None,
) -> tuple[KeyRow, str]:
    """Store a new key; ``expires_in_secs``: it stops working that long from now, on the
    database's clock (the one authentication compares with). Returns the row and the
    plain key (shown once, never stored)."""
    expires_at = None if expires_in_secs is None else utc_after(expires_in_secs)
    for _ in range(_PREFIX_ATTEMPTS):
        key = keygen.generate_key()
        try:
            with conn.begin_nested():
                row = _insert(conn, tenant, key, name=name, scopes=sorted(set(scopes)), expires_at=expires_at)
        except IntegrityError as exc:
            if not unique_violation(exc, "uq_api_keys_prefix", "api_keys.prefix"):
                raise
            continue
        return row, key
    raise PrefixCollision(f"no free key prefix after {_PREFIX_ATTEMPTS} attempts")


def _insert(conn: Connection, tenant: TenantContext, key: str, **values: Any) -> KeyRow:
    stmt = (
        insert(api_keys)
        .values(
            **identity(new_id()),
            tenant_id=tenant.tenant_id,
            prefix=keygen.key_prefix(key),
            key_hash=keygen.hash_key(key),
            **values,
        )
        .returning(*_KEY_COLUMNS)
    )
    return one(conn, stmt, KeyRow)


@tenant_scoped
def adopt(conn: Connection, tenant: TenantContext, key: str, **values: Any) -> KeyRow | None:
    """Make ``key``, which the caller holds already, the tenant's only usable key: stored
    with ``values`` (the columns of a new row) when it is unknown, and every other one
    revoked. None, and nothing changed, when it was revoked before. For the local profile's
    key file."""
    own = api_keys.c.tenant_id == tenant.tenant_id
    known = select(*_KEY_COLUMNS).where(own, api_keys.c.key_hash == keygen.hash_key(key))
    row = one_or_none(conn, known, KeyRow)
    if row is None:
        row = _insert(conn, tenant, key, **values)
    elif row.revoked_at is not None:
        return None
    others = update(api_keys).where(own, api_keys.c.id != row.id, api_keys.c.revoked_at.is_(None))
    conn.execute(others.values(revoked_at=utcnow()))
    return row


@tenant_scoped
def list_for_tenant(conn: Connection, tenant: TenantContext) -> list[KeyRow]:
    stmt = select(*_KEY_COLUMNS).where(api_keys.c.tenant_id == tenant.tenant_id).order_by(api_keys.c.created_at)
    return all_rows(conn, stmt, KeyRow)


@tenant_scoped
def touch_last_used(conn: Connection, tenant: TenantContext, key_id: uuid.UUID) -> None:
    """Record use, at most once every ``LAST_USED_EVERY_SECS`` per key (busy keys cause no
    write per request)."""
    stmt = (
        update(api_keys)
        .where(
            api_keys.c.tenant_id == tenant.tenant_id,
            api_keys.c.id == key_id,
            api_keys.c.revoked_at.is_(None),
            or_(api_keys.c.last_used_at.is_(None), api_keys.c.last_used_at < utc_after(-LAST_USED_EVERY_SECS)),
        )
        .values(last_used_at=utcnow())
    )
    conn.execute(stmt)


@tenant_scoped
def remote_still_allowed(conn: Connection, tenant: TenantContext, key_id: uuid.UUID | None) -> bool:
    """Whether the tenant's key may still send audio to remote engines: it exists, is not
    revoked or expired, has ``remote_allowed``, and its tenant is active. The worker's check
    before audio leaves (its role reads only these columns of ``api_keys``). Added in 0.4.0."""
    if key_id is None:
        return False
    stmt = (
        select(api_keys.c.id)
        .join(tenants, tenants.c.id == api_keys.c.tenant_id)
        .where(
            tenants.c.id == tenant.tenant_id,
            tenants.c.status == "active",
            api_keys.c.tenant_id == tenant.tenant_id,
            api_keys.c.id == key_id,
            api_keys.c.remote_allowed.is_(True),
            api_keys.c.revoked_at.is_(None),
            or_(api_keys.c.expires_at.is_(None), api_keys.c.expires_at > utcnow()),
        )
    )
    return conn.execute(stmt).first() is not None


@cross_tenant
def find_by_hash(conn: Connection, key_hash: str) -> KeyAuth | None:
    """The usable key with this hash: not revoked, not expired, of an active tenant, with
    its tenant's quotas.

    Authentication: the one lookup that runs before the tenant is known.
    """
    stmt = (
        select(*_KEY_COLUMNS, tenants.c.quotas.label("tenant_quotas"))
        .join(tenants, tenants.c.id == api_keys.c.tenant_id)
        .where(
            api_keys.c.key_hash == key_hash,
            api_keys.c.revoked_at.is_(None),
            or_(api_keys.c.expires_at.is_(None), api_keys.c.expires_at > utcnow()),
            tenants.c.status == "active",
        )
    )
    return one_or_none(conn, stmt, KeyAuth)


@dataclass(frozen=True)
class OwnedKey:
    """An active key found by its prefix, and whose it is."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    tenant_name: str


@cross_tenant
def active_by_prefix(conn: Connection, prefix: str) -> OwnedKey | None:
    """The active (not revoked) key with this prefix, or None."""
    stmt = (
        select(api_keys.c.id, api_keys.c.tenant_id, tenants.c.name.label("tenant_name"))
        .join(tenants, api_keys.c.tenant_id == tenants.c.id)
        .where(api_keys.c.prefix == prefix, api_keys.c.revoked_at.is_(None))
    )
    return one_or_none(conn, stmt, OwnedKey)


@cross_tenant
def set_rate_limits(conn: Connection, prefix: str, rate_limits: dict[str, Any] | None) -> bool:
    """Set the rate limits of the active key with this prefix (None or empty: none)."""
    stmt = (
        update(api_keys)
        .where(api_keys.c.prefix == prefix, api_keys.c.revoked_at.is_(None))
        .values(rate_limits=rate_limits or None)
    )
    return changed(conn.execute(stmt))


@cross_tenant
def set_remote_allowed(conn: Connection, prefix: str, allowed: bool) -> bool:
    """Whether the active key with this prefix may send audio to remote engines (within
    its tenant's policy). Added in 0.4.0."""
    stmt = (
        update(api_keys)
        .where(api_keys.c.prefix == prefix, api_keys.c.revoked_at.is_(None))
        .values(remote_allowed=allowed)
    )
    return changed(conn.execute(stmt))


@cross_tenant
def revoke_by_prefix(conn: Connection, prefix: str) -> bool:
    stmt = (
        update(api_keys).where(api_keys.c.prefix == prefix, api_keys.c.revoked_at.is_(None)).values(revoked_at=utcnow())
    )
    return changed(conn.execute(stmt))


@cross_tenant
def list_all(conn: Connection, tenant_name: str | None = None) -> list[KeyListing]:
    """Keys of every tenant (or one), for ``specivo-speech keys list``."""
    stmt = (
        select(
            tenants.c.name.label("tenant_name"),
            api_keys.c.name,
            api_keys.c.prefix,
            api_keys.c.scopes,
            api_keys.c.created_at,
            api_keys.c.last_used_at,
            api_keys.c.revoked_at,
            api_keys.c.expires_at,
            api_keys.c.remote_allowed,
            and_(api_keys.c.expires_at.is_not(None), api_keys.c.expires_at <= utcnow()).label("expired"),
        )
        .join(tenants, tenants.c.id == api_keys.c.tenant_id)
        .where(tenants.c.status != "deleted")
        .order_by(tenants.c.name, api_keys.c.created_at)
    )
    if tenant_name is not None:
        stmt = stmt.where(tenants.c.name == tenant_name)
    return all_rows(conn, stmt, KeyListing)

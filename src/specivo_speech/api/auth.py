"""Bearer-key authentication with scopes. A key resolves to exactly one tenant.

Keys live in ``api_keys`` and are made with ``specivo-speech keys``. There is no other
kind of key, and no header or parameter that selects a tenant: the key decides.

The ``/v1`` routes check keys with ``api.v1.security.require(scope)`` (which also
applies a key's networks); the realtime worker uses ``authenticate`` directly to answer
in its own error format.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from specivo_speech.core import keys
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import keys as key_repo

# Every route dependency that checks a scoped key. The route inventory tests assert that
# each route except the health endpoints carries one of them.
KEY_CHECKS: set = set()


@dataclass(frozen=True)
class Principal:
    tenant: TenantContext
    key_id: uuid.UUID
    key_prefix: str
    scopes: frozenset[str]
    # The key's own limits, checked by the routes that know the client's address.
    allowed_cidrs: tuple[str, ...] | None = None
    local_only: bool = False
    rate_limits: dict[str, Any] | None = field(default=None, hash=False, compare=False)

    def allows(self, scope: str) -> bool:
        return keys.has_scope(self.scopes, scope)


async def authenticate(token: str | None) -> Principal | None:
    """Resolve a bearer token to a principal, or None when it is not a usable key.

    Opens its own short transaction: no connection is held while the request works.
    """
    if not token or not token.startswith(keys.KEY_PREFIX):
        return None
    async with abegin() as conn:
        row = await conn.run_sync(key_repo.find_by_hash, keys.hash_key(token))
        if row is None:
            return None
        tenant = TenantContext(row.tenant_id)
        await conn.run_sync(key_repo.touch_last_used, tenant, row.id)
    return Principal(
        tenant=tenant,
        key_id=row.id,
        key_prefix=row.prefix,
        scopes=frozenset(row.scopes),
        allowed_cidrs=tuple(row.allowed_cidrs) if row.allowed_cidrs is not None else None,
        local_only=row.local_only,
        rate_limits=row.rate_limits,
    )

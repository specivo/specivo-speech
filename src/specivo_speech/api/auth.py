"""Bearer-key authentication with scopes. A key resolves to exactly one tenant.

Keys live in ``api_keys`` and are made with ``specivo-speech keys``. There is no other
kind of key, and no header or parameter that selects a tenant: the key decides.

Routers declare what they need with ``scoped(read=..., write=...)``: GET and HEAD need
the read scope, every other method the write scope. A route takes the ``Principal``
as a parameter to learn its tenant. The realtime worker uses ``authenticate`` directly to
answer in its own error format.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from specivo_speech.core import keys
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import keys as key_repo

_bearer_scheme = HTTPBearer(auto_error=False)


# Every route dependency that checks a scoped key. The route inventory tests assert that
# each route except the health endpoints carries one of them.
KEY_CHECKS: set = set()


@dataclass(frozen=True)
class Principal:
    tenant: TenantContext
    key_id: uuid.UUID
    key_prefix: str
    scopes: frozenset[str]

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
    return Principal(tenant=tenant, key_id=row.id, key_prefix=row.prefix, scopes=frozenset(row.scopes))


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing API key",
        headers={"WWW-Authenticate": "Bearer"},
    )


def scoped(read: str, write: str):
    """Route dependency: GET/HEAD need ``read``, other methods need ``write``."""

    async def dependency(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer_scheme)],
    ) -> Principal:
        principal = await authenticate(credentials.credentials if credentials else None)
        if principal is None:
            raise _unauthorized()
        needed = read if request.method in ("GET", "HEAD") else write
        if not principal.allows(needed):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"API key lacks scope '{needed}'")
        request.state.principal = principal
        return principal

    KEY_CHECKS.add(dependency)
    return dependency


require_read_batch = scoped(read="read", write="batch")
require_admin = scoped(read="admin", write="admin")
# Deployment-wide views (every tenant's counts, the workers, the host): operator keys only.
require_operator = scoped(read=keys.OPERATOR, write=keys.OPERATOR)
require_read = scoped(read="read", write="read")

"""Bearer-key authentication with scopes.

Keys live in ``api_clients``/``api_keys`` (see core/keys.py). The ``API_KEY`` setting,
when set, is still accepted as a legacy key with every scope, so the web pages and old
clients keep working; its known default ``dev-api-key`` is accepted only with
``ENVIRONMENT=development``.

Routers declare what they need with ``scoped(read=..., write=...)``: GET and HEAD need
the read scope, every other method the write scope. The realtime worker uses
``authenticate`` directly to answer in its own error format.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo_speech.api.database import get_db
from specivo_speech.core import keys
from specivo_speech.core.settings import DEFAULT_API_KEY, Settings, get_settings

_bearer_scheme = HTTPBearer(auto_error=False)

_LOOKUP_SQL = text(
    """
    SELECT k.id AS key_id, c.name AS client, c.scopes AS scopes
    FROM api_keys k JOIN api_clients c ON c.id = k.client_id
    WHERE k.key_hash = :key_hash AND k.revoked_at IS NULL AND c.active
    """
)
# Written at most once a minute per key, so busy keys do not cause a write per request.
_TOUCH_SQL = text(
    """
    UPDATE api_keys SET last_used_at = now()
    WHERE id = :key_id AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute')
    """
)


@dataclass(frozen=True)
class Principal:
    client: str
    scopes: frozenset[str]
    legacy: bool = False

    def allows(self, scope: str) -> bool:
        return keys.has_scope(self.scopes, scope)


def legacy_key_accepted(settings: Settings) -> bool:
    if not settings.api_key:
        return False
    return settings.api_key != DEFAULT_API_KEY or settings.environment == "development"


async def authenticate(token: str | None, settings: Settings, db: AsyncSession) -> Principal | None:
    """Resolve a bearer token to a principal, or None when it is not a valid key."""
    if not token:
        return None
    if legacy_key_accepted(settings) and hmac.compare_digest(token, settings.api_key):
        return Principal(client="legacy-api-key", scopes=frozenset(keys.SCOPES), legacy=True)
    if not token.startswith(keys.KEY_PREFIX):
        return None
    row = (await db.execute(_LOOKUP_SQL, {"key_hash": keys.hash_key(token)})).mappings().first()
    if row is None:
        return None
    await db.execute(_TOUCH_SQL, {"key_id": row["key_id"]})
    await db.commit()
    return Principal(client=row["client"], scopes=frozenset(row["scopes"]))


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing API key",
        headers={"WWW-Authenticate": "Bearer"},
    )


def scoped(read: str, write: str):
    """Router dependency: GET/HEAD need ``read``, other methods need ``write``."""

    async def dependency(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer_scheme)],
        settings: Annotated[Settings, Depends(get_settings)],
        db: Annotated[AsyncSession, Depends(get_db)],
    ) -> Principal:
        principal = await authenticate(credentials.credentials if credentials else None, settings, db)
        if principal is None:
            raise _unauthorized()
        needed = read if request.method in ("GET", "HEAD") else write
        if not principal.allows(needed):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"API key lacks scope '{needed}'")
        request.state.principal = principal
        return principal

    return dependency


require_read_batch = scoped(read="read", write="batch")
require_admin = scoped(read="admin", write="admin")
require_read = scoped(read="read", write="read")

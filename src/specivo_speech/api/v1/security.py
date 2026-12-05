"""The key check of every ``/v1`` route: authentication, then the key's own limits, then the scope.

The order is fixed and comes before any lookup, so an answer never tells a caller
without the scope whether an id exists:

1. ``401 unauthorized``: no key, or one that is unknown, revoked, expired or of a
   suspended tenant (``WWW-Authenticate: Bearer``).
2. ``403 address_not_allowed``: the client address is outside the key's networks
   (``allowed_cidrs``; a ``local_only`` key: a loopback peer and no forwarding header,
   see ``api.auth``). The answer never lists the networks.
3. ``403 forbidden``: the key carries ``rate_limits``, which this release does not
   enforce; it is refused rather than used without them.
4. ``403 insufficient_scope`` with ``details.required_scope``.

The client address is ``request.client.host`` (see ``api.auth`` for what a proxy must do).
Only a key that passed all four checks has its ``last_used_at`` recorded.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from specivo_speech.api.auth import KEY_CHECKS, Principal, Restriction, authenticate, check_restrictions, record_use
from specivo_speech.api.v1.errors import ApiError, ErrorCode

_bearer = HTTPBearer(auto_error=False, description="An API key, `ssk_...`.")


def _unauthorized() -> ApiError:
    return ApiError(401, ErrorCode.UNAUTHORIZED, "A valid API key is required.", headers={"WWW-Authenticate": "Bearer"})


def require(scope: str) -> Callable[..., Awaitable[Principal]]:
    """Route dependency: a usable key of a tenant, allowed from here, with ``scope``."""

    async def check(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)],
    ) -> Principal:
        principal = await authenticate(credentials.credentials if credentials else None)
        if principal is None:
            raise _unauthorized()
        host = request.client.host if request.client else None
        restriction = check_restrictions(principal, host, request.headers)
        if restriction is Restriction.ADDRESS:
            raise ApiError(403, ErrorCode.ADDRESS_NOT_ALLOWED, "This key cannot be used from this address.")
        if restriction is Restriction.RATE_LIMITS:
            message = "This key has rate limits, which this release cannot enforce; use another key."
            raise ApiError(403, ErrorCode.FORBIDDEN, message)
        if not principal.allows(scope):
            raise ApiError(
                403,
                ErrorCode.INSUFFICIENT_SCOPE,
                f"This key lacks the '{scope}' scope.",
                details={"required_scope": scope},
            )
        await record_use(principal)
        request.state.principal = principal
        return principal

    check.__name__ = f"require_{scope}"
    KEY_CHECKS.add(check)
    return check


require_read = require("read")
require_batch = require("batch")
require_operator = require("operator")
require_recognize = require("recognize")
require_webhooks = require("webhooks")

Reader = Annotated[Principal, Depends(require_read)]
Writer = Annotated[Principal, Depends(require_batch)]
Operator = Annotated[Principal, Depends(require_operator)]
WebhookAdmin = Annotated[Principal, Depends(require_webhooks)]

"""The key check of every ``/v1`` route: authentication, then the key's own limits, then the scope.

The order is fixed and comes before any lookup, so an answer never tells a caller
without the scope whether an id exists:

1. ``401 unauthorized``: no key, or one that is unknown, revoked, expired or of a
   suspended tenant (``WWW-Authenticate: Bearer``).
2. ``403 address_not_allowed``: the client address is outside the key's networks
   (``allowed_cidrs``, or loopback only for a ``local_only`` key). The answer never
   lists the networks.
3. ``403 forbidden``: the key carries ``rate_limits``, which this release does not
   enforce; it is refused rather than used without them.
4. ``403 insufficient_scope`` with ``details.required_scope``.

The client address is ``request.client.host``: the proxy's own address unless
``PROXY_HEADERS`` is on and the proxy is in ``FORWARDED_ALLOW_IPS`` (uvicorn resolves
``X-Forwarded-For`` from trusted proxies only).
"""

from __future__ import annotations

import ipaddress
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from specivo_speech.api.auth import KEY_CHECKS, Principal, authenticate
from specivo_speech.api.v1.errors import ApiError, ErrorCode

_bearer = HTTPBearer(auto_error=False, description="An API key, `ssk_...`.")

_LOOPBACK = ("127.0.0.0/8", "::1/128")


def _unauthorized() -> ApiError:
    return ApiError(401, ErrorCode.UNAUTHORIZED, "A valid API key is required.", headers={"WWW-Authenticate": "Bearer"})


def address_allowed(principal: Principal, host: str | None) -> bool:
    """The client address is inside every network list the key carries."""
    lists = [list(principal.allowed_cidrs)] if principal.allowed_cidrs is not None else []
    if principal.local_only:
        lists.append(list(_LOOPBACK))
    if not lists:
        return True
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return all(_inside(address, networks) for networks in lists)


def _inside(address: ipaddress.IPv4Address | ipaddress.IPv6Address, networks: list[str]) -> bool:
    for network in networks:
        try:
            if address in ipaddress.ip_network(network, strict=False):
                return True
        except ValueError:
            continue  # a malformed stored entry matches nothing
    return False


def require(scope: str) -> Callable[..., Awaitable[Principal]]:
    """Route dependency: a usable key of a tenant, allowed from here, with ``scope``."""

    async def check(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)],
    ) -> Principal:
        principal = await authenticate(credentials.credentials if credentials else None)
        if principal is None:
            raise _unauthorized()
        if not address_allowed(principal, request.client.host if request.client else None):
            raise ApiError(403, ErrorCode.ADDRESS_NOT_ALLOWED, "This key cannot be used from this address.")
        if principal.rate_limits:
            message = "This key has rate limits, which this release cannot enforce; use another key."
            raise ApiError(403, ErrorCode.FORBIDDEN, message)
        if not principal.allows(scope):
            raise ApiError(
                403,
                ErrorCode.INSUFFICIENT_SCOPE,
                f"This key lacks the '{scope}' scope.",
                details={"required_scope": scope},
            )
        request.state.principal = principal
        return principal

    check.__name__ = f"require_{scope}"
    KEY_CHECKS.add(check)
    return check


require_read = require("read")
require_batch = require("batch")
require_operator = require("operator")

Reader = Annotated[Principal, Depends(require_read)]
Writer = Annotated[Principal, Depends(require_batch)]
Operator = Annotated[Principal, Depends(require_operator)]

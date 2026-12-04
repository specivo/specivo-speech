"""Bearer-key authentication with scopes. A key resolves to exactly one tenant.

Keys live in ``api_keys`` and are made with ``specivo-speech keys``. There is no other
kind of key, and no header or parameter that selects a tenant: the key decides.

The ``/v1`` routes check keys with ``api.v1.security.require(scope)``; the realtime
worker uses ``authenticate`` and ``check_restrictions`` directly to answer in its own
error format. Both apply the key's own restrictions the same way.

**Client address.** ``request.client.host`` is the TCP peer, or, with ``PROXY_HEADERS``
on and the peer in ``FORWARDED_ALLOW_IPS``, the address uvicorn takes from
``X-Forwarded-For``. ``allowed_cidrs`` is only as good as that header: the proxy must
overwrite it (not append to what the client sent). A ``local_only`` key is stricter:
the peer must be loopback **and** the request must carry no ``X-Forwarded-For`` or
``Forwarded`` header, so a request relayed by a proxy (or one that claims to be) never
counts as local.
"""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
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


class Restriction(StrEnum):
    """Why a valid key may not be used for this request."""

    ADDRESS = "address_not_allowed"
    RATE_LIMITS = "rate_limits_unsupported"


_LOOPBACK = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
_FORWARDING_HEADERS = ("x-forwarded-for", "forwarded")


def check_restrictions(principal: Principal, host: str | None, headers: Mapping[str, str]) -> Restriction | None:
    """The key's own restrictions on this request, checked after authentication and before
    the scope: its networks, then its rate limits (which this release cannot enforce, so a
    key that carries them is refused rather than used without them)."""
    if not address_allowed(principal, host, headers):
        return Restriction.ADDRESS
    if principal.rate_limits:
        return Restriction.RATE_LIMITS
    return None


def address_allowed(principal: Principal, host: str | None, headers: Mapping[str, str]) -> bool:
    """The client address is inside the key's ``allowed_cidrs``, and for a ``local_only``
    key the peer is loopback and nothing was forwarded."""
    if principal.allowed_cidrs is None and not principal.local_only:
        return True
    address = _address(host)
    if address is None:
        return False
    if principal.allowed_cidrs is not None and not _inside(address, principal.allowed_cidrs):
        return False
    if principal.local_only:
        forwarded = any(headers.get(name) for name in _FORWARDING_HEADERS)
        return not forwarded and any(address in net for net in _LOOPBACK)
    return True


def _address(host: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host or "")
    except ValueError:
        return None


def _inside(address: ipaddress.IPv4Address | ipaddress.IPv6Address, networks: tuple[str, ...]) -> bool:
    for network in networks:
        try:
            if address in ipaddress.ip_network(network, strict=False):
                return True
        except ValueError:
            continue  # a malformed stored entry matches nothing
    return False

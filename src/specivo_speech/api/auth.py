"""Bearer-key authentication with scopes. A key resolves to exactly one tenant.

Keys live in ``api_keys`` and are made with ``specivo-speech keys``. There is no other
kind of key, and no header or parameter that selects a tenant: the key decides.

The ``/v1`` routes (also those of the realtime worker) check keys with
``api.v1.security.require(scope)``, which adds the throttle of failed lookups and the
rate limits (``api.rate_limit``).

**Client address.** ``request.client.host`` is the TCP peer, or, with ``PROXY_HEADERS``
on and the peer in ``FORWARDED_ALLOW_IPS``, the address uvicorn takes from
``X-Forwarded-For``. ``allowed_cidrs`` is only as good as that header: the proxy must
overwrite it (not append to what the client sent). A ``local_only`` key is stricter:
the peer must be loopback **and** the request must carry no ``X-Forwarded-For`` or
``Forwarded`` header, so a request relayed by a proxy (or one that claims to be) never
counts as local. An IPv4-mapped IPv6 address (``::ffff:192.0.2.10``, what a dual-stack
socket reports for an IPv4 client) is compared as the IPv4 address it carries, and so is a
stored network written in that form.

**Cost.** The lookup is one indexed SELECT outside a transaction (no BEGIN or COMMIT). A
key's ``last_used_at`` is written by ``record_use`` only after the key passed every check,
and at most once a minute: a key used within the last minute costs no write. No key is let
in without its lookup, so a revoked or expired key, or one of a suspended tenant, is refused
from the next request on. Only a refusal may skip the lookup: that of a key out of its own
rate limit, for a few seconds (``api.rate_limit.RefusedKeys``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from specivo_speech.core import keys
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin, aread
from specivo_speech.store.repos import keys as key_repo

log = logging.getLogger("api.auth")

# The longest a request waits for its key's ``last_used_at`` write (it is only a record).
RECORD_USE_SECS = 0.5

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
    # The key may send audio to remote engines, within its tenant's policy (added in 0.4.0).
    remote_allowed: bool = False
    rate_limits: dict[str, Any] | None = field(default=None, hash=False, compare=False)
    # The tenant's quotas as read with the key (its requests per minute; ``core.quotas``).
    tenant_quotas: dict[str, Any] | None = field(default=None, hash=False, compare=False)
    # The key's ``last_used_at`` was under a minute old at authentication, on the
    # database's clock: ``record_use`` skips the write.
    used_recently: bool = field(default=False, hash=False, compare=False)

    def allows(self, scope: str) -> bool:
        return keys.has_scope(self.scopes, scope)


async def authenticate(token: str | None) -> Principal | None:
    """Resolve a bearer token to a principal, or None when it is not a usable key.

    One read on a pooled connection, outside a transaction; no connection is held while
    the request works. Writes nothing: the caller runs ``record_use`` once the key passed
    its restrictions and the scope.
    """
    if not token or not token.startswith(keys.KEY_PREFIX):
        return None
    async with aread() as conn:
        row = await conn.run_sync(key_repo.find_by_hash, keys.hash_key(token))
    if row is None:
        return None
    return Principal(
        tenant=TenantContext(row.tenant_id),
        key_id=row.id,
        key_prefix=row.prefix,
        scopes=frozenset(row.scopes),
        allowed_cidrs=tuple(row.allowed_cidrs) if row.allowed_cidrs is not None else None,
        local_only=row.local_only,
        remote_allowed=row.remote_allowed,
        rate_limits=row.rate_limits,
        tenant_quotas=row.tenant_quotas,
        used_recently=row.used_recently,
    )


async def record_use(principal: Principal) -> None:
    """Set the key's ``last_used_at``, after every check passed; skipped while the value
    read at authentication is under a minute old (judged on the database's clock by the
    lookup itself, and checked again by the write). Best effort and bounded: a write that
    fails or takes longer than ``RECORD_USE_SECS`` (a saturated pool) is given up and
    logged (the key prefix and the error type), and the request goes on."""
    if principal.used_recently:
        return
    try:
        async with asyncio.timeout(RECORD_USE_SECS), abegin(principal.tenant) as conn:
            await conn.run_sync(key_repo.touch_last_used, principal.tenant, principal.key_id)
    except (SQLAlchemyError, TimeoutError) as exc:
        log.warning("last use of key %s not recorded: %s", principal.key_prefix, type(exc).__name__)


class Restriction(StrEnum):
    """Why a valid key may not be used for this request."""

    ADDRESS = "address_not_allowed"


_LOOPBACK = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
_FORWARDING_HEADERS = ("x-forwarded-for", "forwarded")


def check_restrictions(principal: Principal, host: str | None, headers: Mapping[str, str]) -> Restriction | None:
    """The key's own restrictions on this request, checked after authentication and before
    the scope: its networks. (Its rate limits are counted by ``api.rate_limit``.)"""
    if not address_allowed(principal, host, headers):
        return Restriction.ADDRESS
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


type _Address = ipaddress.IPv4Address | ipaddress.IPv6Address
type _Network = ipaddress.IPv4Network | ipaddress.IPv6Network

# IPv4-mapped IPv6 addresses (RFC 4291, section 2.5.5.2).
_MAPPED = ipaddress.IPv6Network("::ffff:0:0/96")


def _address(host: str | None) -> _Address | None:
    """The client address; an IPv4-mapped IPv6 address as the IPv4 address it carries."""
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _network(value: str) -> _Network:
    """A stored network; one inside ``::ffff:0:0/96`` as the IPv4 network it maps."""
    network = ipaddress.ip_network(value, strict=False)
    if isinstance(network, ipaddress.IPv6Network) and network.subnet_of(_MAPPED):
        mapped = network.network_address.ipv4_mapped
        assert mapped is not None  # inside ::ffff:0:0/96
        return ipaddress.IPv4Network((mapped, network.prefixlen - 96))
    return network


def _inside(address: _Address, networks: tuple[str, ...]) -> bool:
    for value in networks:
        try:
            network = _network(value)
        except ValueError:
            continue  # a malformed stored entry matches nothing
        if address in network:
            return True
    return False

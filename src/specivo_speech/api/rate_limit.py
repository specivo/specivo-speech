"""Request rate limits in the process: token buckets per key and per tenant, and a
throttle of failed key lookups per client address.

**Per key and tenant.** A key's ``rate_limits`` (``{"requests_per_minute": N}``, set
with ``specivo-speech keys limit``) and its tenant's ``requests_per_minute`` quota
(default ``TENANT_REQUESTS_PER_MINUTE``) are token buckets: up to N requests at once,
refilled at N per minute. A request takes one token from each bucket that applies, or
none when one is empty: then 429 ``rate_limited`` with ``Retry-After`` (seconds until a
token is back). Every answer to a limited key carries the IETF headers
(draft-ietf-httpapi-ratelimit-headers):

    RateLimit-Policy: "key";q=60;w=60, "tenant";q=600;w=60
    RateLimit: "key";r=59;t=1, "tenant";r=599;t=1

``q`` the quota per window ``w`` (seconds), ``r`` the requests left now, ``t`` the
seconds until the bucket is full again.

**Failed lookups.** A key-shaped bearer token (``ssk_...``) that is not a usable key
costs one database lookup; a missing or other token costs none and is never counted.
Each client address (an IPv6 one by its /64) may fail ``AUTH_FAILURE_BURST`` times at
once, refilled at ``AUTH_FAILURES_PER_MINUTE``; beyond that its key lookups are answered
429 before the database is asked. A token that authenticated in the last
``KNOWN_GOOD_SECS`` passes the throttle (and is still looked up, so a revoked key stops at
once and loses its pass), so clients behind one proxy address keep working while someone
there sends bad keys.

Buckets live in each process (each API replica and the realtime worker): a deployment
with several replicas allows up to that many times the limit. The tables are bounded
(``MAX_TRACKED``); the least recently used entry goes first.
"""

from __future__ import annotations

import ipaddress
import math
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass
from typing import Any

from specivo_speech.core import quotas

WINDOW_SECS = 60
# Entries each table keeps at most (buckets, addresses, known-good keys).
MAX_TRACKED = 10_000
# How long a key that authenticated passes the failed-lookup throttle of its address.
KNOWN_GOOD_SECS = 600.0

# The field of a key's ``rate_limits`` this release reads.
KEY_REQUESTS_PER_MINUTE = "requests_per_minute"

Clock = Callable[[], float]


class TokenBucket:
    """``capacity`` tokens, refilled at ``per_sec``; time from a monotonic clock."""

    __slots__ = ("capacity", "per_sec", "stamp", "tokens")

    def __init__(self, capacity: float, per_sec: float, now: float) -> None:
        self.capacity = capacity
        self.per_sec = per_sec
        self.tokens = capacity
        self.stamp = now

    def refill(self, now: float) -> None:
        self.tokens = min(self.capacity, self.tokens + (now - self.stamp) * self.per_sec)
        self.stamp = now

    def available(self, now: float) -> bool:
        self.refill(now)
        return self.tokens >= 1

    def take(self) -> None:
        self.tokens -= 1

    def wait_secs(self) -> int:
        """Whole seconds until one token is back (at least 1)."""
        return max(1, math.ceil((1 - self.tokens) / self.per_sec))

    def full_in_secs(self) -> int:
        return max(0, math.ceil((self.capacity - self.tokens) / self.per_sec))


class Table[K: Hashable, V]:
    """A bounded mapping: the least recently used entry goes first when it is full."""

    def __init__(self, max_entries: int = MAX_TRACKED) -> None:
        self._max = max_entries
        self._items: OrderedDict[K, V] = OrderedDict()

    def get(self, key: K) -> V | None:
        value = self._items.get(key)
        if value is not None:
            self._items.move_to_end(key)
        return value

    def put(self, key: K, value: V) -> None:
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self._max:
            self._items.popitem(last=False)

    def pop(self, key: K) -> None:
        self._items.pop(key, None)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)


@dataclass(frozen=True)
class Limit:
    """One bucket a request draws from: its policy name, whose it is, the rate."""

    name: str  # "key" or "tenant"
    owner: Hashable
    per_minute: int


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    headers: dict[str, str]
    retry_after: int = 0


class Buckets:
    """The token buckets of every key and tenant this process has seen."""

    def __init__(self, clock: Clock = time.monotonic) -> None:
        self._clock = clock
        self._table: Table[tuple[str, Hashable], TokenBucket] = Table()

    def _bucket(self, limit: Limit, now: float) -> TokenBucket:
        key = (limit.name, limit.owner)
        bucket = self._table.get(key)
        if bucket is None or bucket.capacity != limit.per_minute:
            bucket = TokenBucket(limit.per_minute, limit.per_minute / WINDOW_SECS, now)
            self._table.put(key, bucket)
        return bucket

    def check(self, limits: list[Limit]) -> Verdict:
        """Take a token from every bucket, or from none when one is empty."""
        if not limits:
            return Verdict(True, {})
        now = self._clock()
        buckets = [(limit, self._bucket(limit, now)) for limit in limits]
        empty = [bucket for _, bucket in buckets if not bucket.available(now)]
        if not empty:
            for _, bucket in buckets:
                bucket.take()
        verdict_headers = headers(buckets)
        if empty:
            wait = max(bucket.wait_secs() for bucket in empty)
            return Verdict(False, {**verdict_headers, "Retry-After": str(wait)}, wait)
        return Verdict(True, verdict_headers)

    def clear(self) -> None:
        self._table.clear()


def headers(buckets: list[tuple[Limit, TokenBucket]]) -> dict[str, str]:
    """``RateLimit-Policy`` and ``RateLimit`` for these buckets."""
    policy = ", ".join(f'"{limit.name}";q={limit.per_minute};w={WINDOW_SECS}' for limit, _ in buckets)
    state = ", ".join(f'"{limit.name}";r={int(bucket.tokens)};t={bucket.full_in_secs()}' for limit, bucket in buckets)
    return {"RateLimit-Policy": policy, "RateLimit": state}


def key_per_minute(rate_limits: Mapping[str, Any] | None) -> int:
    """A key's own requests per minute; 0 when it has none (or a malformed one)."""
    value = (rate_limits or {}).get(KEY_REQUESTS_PER_MINUTE)
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= quotas.LIMIT_MAX:
        return value
    return 0


def limits_of(
    key_id: Hashable, rate_limits: Mapping[str, Any] | None, tenant_id: Hashable, tenant_quotas: Any, settings: Any
) -> list[Limit]:
    """The buckets a request of this key draws from."""
    found = []
    per_key = key_per_minute(rate_limits)
    if per_key:
        found.append(Limit("key", key_id, per_key))
    per_tenant = int(quotas.limit(tenant_quotas, quotas.REQUESTS_PER_MINUTE, settings))
    if per_tenant > 0:
        found.append(Limit("tenant", tenant_id, per_tenant))
    return found


def address_key(address: str | None) -> str:
    """The bucket of a client address: an IPv6 address counts by its /64 (one host's
    usual allocation), so rotating within it gains nothing."""
    if not address:
        return ""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 6:
        return str(ipaddress.ip_network(f"{parsed}/64", strict=False))
    return str(parsed)


class AuthThrottle:
    """Failed key lookups per client address, and the keys that authenticated lately."""

    def __init__(self, clock: Clock = time.monotonic) -> None:
        self._clock = clock
        self._addresses: Table[str, TokenBucket] = Table()
        self._good: Table[str, float] = Table()

    def refused(self, address: str | None, key_hash: str, per_minute: int, burst: int) -> int | None:
        """Seconds to wait when this address has used up its failures (and the token is
        not a key that authenticated lately); None: look the token up."""
        if per_minute <= 0:
            return None
        now = self._clock()
        if (self._good.get(key_hash) or 0) > now:
            return None
        bucket = self._addresses.get(address_key(address))
        if bucket is None or bucket.available(now):
            return None
        return bucket.wait_secs()

    def failed(self, address: str | None, key_hash: str, per_minute: int, burst: int) -> None:
        """A lookup found no usable key: one failure for the address (never below an empty
        bucket, so the wait stays at most one token's time), and the token is no longer
        known good (a revoked key)."""
        self._good.pop(key_hash)
        if per_minute <= 0:
            return
        now = self._clock()
        key = address_key(address)
        bucket = self._addresses.get(key)
        if bucket is None or bucket.capacity != burst:
            bucket = TokenBucket(burst, per_minute / WINDOW_SECS, now)
            self._addresses.put(key, bucket)
        bucket.refill(now)
        bucket.tokens = max(0.0, bucket.tokens - 1)

    def succeeded(self, key_hash: str) -> None:
        self._good.put(key_hash, self._clock() + KNOWN_GOOD_SECS)

    def clear(self) -> None:
        self._addresses.clear()
        self._good.clear()


# The process's tables (the API and the realtime worker each have their own).
BUCKETS = Buckets()
AUTH_FAILURES = AuthThrottle()


def clear() -> None:
    """Forget every bucket (tests)."""
    BUCKETS.clear()
    AUTH_FAILURES.clear()

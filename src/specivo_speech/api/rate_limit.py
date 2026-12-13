"""Request rate limits in the process: token buckets per key and per tenant, the keys
refused lately, and a throttle of failed key lookups per client address.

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

**Keys refused lately.** A key refused by its own limit is remembered for ``RECHECK_SECS``
(``RefusedKeys``): while its bucket stays empty, its requests get the same 429 without a
key lookup. Remembered under the SHA-256 of the whole token (never the token, and never its
public prefix, which would let anyone's wrong keys refuse the real one), and only after the
lookup found the key, so tokens that are no keys are never in the table and push nothing
out of it. Python's dictionaries compare two digests only after their per-process random
hashes match, and a digest cannot be chosen, so the lookup's timing tells a guesser nothing.

**Failed lookups.** A key-shaped bearer token (``ssk_...``) that is not a usable key
costs one database lookup; a missing or other token costs none and is never counted.
Each client address (an IPv6 one by its /64; one shared bucket for a missing or
non-IP address) may fail ``AUTH_FAILURE_BURST`` times at once per key prefix (the
public first characters of a token), refilled at ``AUTH_FAILURES_PER_MINUTE``, and ten
times that across all prefixes; beyond that its key lookups are answered 429 before the
database is asked. A bad token so spends its own prefix's budget first: someone behind
a shared proxy address sending bad keys does not lock out the others' keys at once.
A token that authenticated in the last ``KNOWN_GOOD_SECS`` passes the throttle (and is
still looked up, so a revoked key stops at once and loses its pass), so clients behind
one proxy address keep working while someone there sends bad keys.

Buckets live in each process (each API replica and each realtime worker) and are not
shared, by design: N processes allow up to N times the limit. The limits that must hold
across processes are checked in the database: the quotas (``api.v1.services.admission``) and
the webhook sends (``api.v1.services.webhook_sends``).
The tables are bounded (``MAX_TRACKED``); the least recently used entry goes first.
"""

from __future__ import annotations

import ipaddress
import math
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable, Mapping
from dataclasses import dataclass
from typing import Any

from specivo_speech.api.auth import Principal
from specivo_speech.core import quotas

WINDOW_SECS = 60
# Entries each table keeps at most (buckets, addresses, known-good keys).
MAX_TRACKED = 10_000
# How long a key that authenticated passes the failed-lookup throttle of its address: a day,
# so a client that runs once a night keeps its pass. It saves no lookup.
KNOWN_GOOD_SECS = 24 * 3600.0
# How long a key refused by its own limit may be refused again without a lookup: the most
# a revocation, a suspended tenant or a raised limit waits for such a key.
RECHECK_SECS = 5.0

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

    name: str  # ``KEY_LIMIT`` or ``TENANT_LIMIT``
    owner: Hashable
    per_minute: int


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    headers: dict[str, str]
    retry_after: int = 0
    # The limits whose bucket was empty (``key``, ``tenant``).
    refused_by: tuple[str, ...] = ()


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
        refused = _refusal(buckets, now)
        if refused is not None:
            return refused
        for _, bucket in buckets:
            bucket.take()
        return Verdict(True, headers(buckets))

    def still_refused(self, limits: list[Limit], name: str) -> Verdict | None:
        """The refusal ``check`` would answer while the bucket of the limit ``name`` is
        empty, else None. Takes no token and makes no bucket: ``limits`` may be out of
        date, and a bucket that is gone or has another size now is for ``check`` to judge."""
        buckets = []
        for limit in limits:
            bucket = self._table.get((limit.name, limit.owner))
            if bucket is None or bucket.capacity != limit.per_minute:
                return None
            buckets.append((limit, bucket))
        refused = _refusal(buckets, self._clock())
        return refused if refused is not None and name in refused.refused_by else None

    def clear(self) -> None:
        self._table.clear()


def _refusal(buckets: list[tuple[Limit, TokenBucket]], now: float) -> Verdict | None:
    """The verdict when one of these buckets is empty; None: every one has a token."""
    refused = [(limit, bucket) for limit, bucket in buckets if not bucket.available(now)]
    if not refused:
        return None
    wait = max(bucket.wait_secs() for _, bucket in refused)
    names = tuple(limit.name for limit, _ in refused)
    return Verdict(False, {**headers(buckets), "Retry-After": str(wait)}, wait, names)


class RefusedKeys[P]:
    """What the last lookup found for each key its own limit refused lately (by the token's
    hash), kept ``RECHECK_SECS`` from that lookup: a refusal without one does not extend it."""

    def __init__(self, clock: Clock = time.monotonic) -> None:
        self._clock = clock
        self._table: Table[str, tuple[P, float]] = Table()

    def get(self, key_hash: str) -> P | None:
        found = self._table.get(key_hash)
        return found[0] if found is not None and found[1] > self._clock() else None

    def put(self, key_hash: str, principal: P) -> None:
        self._table.put(key_hash, (principal, self._clock() + RECHECK_SECS))

    def forget(self, key_hash: str) -> None:
        self._table.pop(key_hash)

    def clear(self) -> None:
        self._table.clear()

    def __len__(self) -> int:
        return len(self._table)


def headers(buckets: list[tuple[Limit, TokenBucket]]) -> dict[str, str]:
    """``RateLimit-Policy`` and ``RateLimit`` for these buckets."""
    shown: dict[str, str] = {}
    for limit, bucket in buckets:
        state = bucket_headers(
            limit.name, limit.per_minute, left=int(bucket.tokens), full_in_secs=bucket.full_in_secs()
        )
        shown = merge_headers(shown, state)
    return shown


def bucket_headers(name: str, per_minute: int, *, left: int, full_in_secs: int) -> dict[str, str]:
    """``RateLimit-Policy`` and ``RateLimit`` of one bucket, whoever keeps it."""
    return {
        "RateLimit-Policy": f'"{name}";q={per_minute};w={WINDOW_SECS}',
        "RateLimit": f'"{name}";r={left};t={full_in_secs}',
    }


def merge_headers(first: Mapping[str, str] | None, second: Mapping[str, str]) -> dict[str, str]:
    """``RateLimit-Policy`` and ``RateLimit`` of two checks of one request as one list each
    (neither mapping changes)."""
    merged = dict(first or {})
    for name, value in second.items():
        merged[name] = f"{merged[name]}, {value}" if merged.get(name) else value
    return merged


def key_per_minute(rate_limits: Mapping[str, Any] | None) -> int:
    """A key's own requests per minute; 0 when it has none (or a malformed one)."""
    value = (rate_limits or {}).get(KEY_REQUESTS_PER_MINUTE)
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= quotas.LIMIT_MAX:
        return value
    return 0


# The names of the request buckets (``speech_rate_limit_refusals_total{limit}``).
KEY_LIMIT = "key"
TENANT_LIMIT = "tenant"
# Webhook `test` and `redeliver` calls: counted in the database (``api.v1.services.webhook_sends``).
WEBHOOK_SENDS = "webhook_sends"


def limits_of(
    key_id: Hashable, rate_limits: Mapping[str, Any] | None, tenant_id: Hashable, tenant_quotas: Any, settings: Any
) -> list[Limit]:
    """The buckets a request of this key draws from."""
    found = []
    per_key = key_per_minute(rate_limits)
    if per_key:
        found.append(Limit(KEY_LIMIT, key_id, per_key))
    per_tenant = int(quotas.limit(tenant_quotas, quotas.REQUESTS_PER_MINUTE, settings))
    if per_tenant > 0:
        found.append(Limit(TENANT_LIMIT, tenant_id, per_tenant))
    return found


# An address's budget across all key prefixes: this many times the budget of one prefix.
ADDRESS_FACTOR = 10
# The one bucket of every client address that is missing or not an IP address.
UNKNOWN_ADDRESS = "unknown"


def address_key(address: str | None) -> str:
    """The bucket of a client address: an IPv6 address counts by its /64 (one host's
    usual allocation), so rotating within it gains nothing; anything that is not an IP
    address shares one bucket (never a key of the client's choosing)."""
    try:
        parsed = ipaddress.ip_address(address or "")
    except ValueError:
        return UNKNOWN_ADDRESS
    if parsed.version == 6:
        return str(ipaddress.ip_network(f"{parsed}/64", strict=False))
    return str(parsed)


@dataclass(frozen=True)
class Attempt:
    """One key lookup: the client address, the token's hash and its public prefix."""

    address: str | None
    key_hash: str
    prefix: str


@dataclass(frozen=True)
class Budget:
    """``AUTH_FAILURES_PER_MINUTE`` and ``AUTH_FAILURE_BURST`` (0 per minute: off)."""

    per_minute: int
    burst: int


class AuthThrottle:
    """Failed key lookups per client address and key prefix (a bad token spends the
    budget of its own prefix, so it cannot lock out the other keys used from the same
    proxy address), with a larger budget per address across prefixes as a backstop;
    and the keys that authenticated lately."""

    def __init__(self, clock: Clock = time.monotonic) -> None:
        self._clock = clock
        self._buckets: Table[tuple[str, str], TokenBucket] = Table()
        self._good: Table[str, float] = Table()

    @staticmethod
    def _keys(attempt: Attempt) -> list[tuple[tuple[str, str], int]]:
        address = address_key(attempt.address)
        return [((address, attempt.prefix), 1), ((address, ""), ADDRESS_FACTOR)]

    def refused(self, attempt: Attempt, budget: Budget) -> int | None:
        """Seconds to wait when this address (and prefix) has used up its failures and
        the token is not a key that authenticated lately; None: look the token up."""
        if budget.per_minute <= 0:
            return None
        now = self._clock()
        if (self._good.get(attempt.key_hash) or 0) > now:
            return None
        waits = []
        for key, _ in self._keys(attempt):
            bucket = self._buckets.get(key)
            if bucket is not None and not bucket.available(now):
                waits.append(bucket.wait_secs())
        return max(waits) if waits else None

    def failed(self, attempt: Attempt, budget: Budget) -> None:
        """A lookup found no usable key: one failure for the prefix and the address
        (never below an empty bucket, so the wait stays at most one token's time), and
        the token is no longer known good (a revoked key)."""
        self._good.pop(attempt.key_hash)
        if budget.per_minute <= 0:
            return
        now = self._clock()
        for key, factor in self._keys(attempt):
            capacity = budget.burst * factor
            bucket = self._buckets.get(key)
            if bucket is None or bucket.capacity != capacity:
                bucket = TokenBucket(capacity, budget.per_minute * factor / WINDOW_SECS, now)
                self._buckets.put(key, bucket)
            bucket.refill(now)
            bucket.tokens = max(0.0, bucket.tokens - 1)

    def succeeded(self, key_hash: str) -> None:
        self._good.put(key_hash, self._clock() + KNOWN_GOOD_SECS)

    def clear(self) -> None:
        self._buckets.clear()
        self._good.clear()


# The process's tables (the API and the realtime worker each have their own).
BUCKETS = Buckets()
REFUSED_KEYS: RefusedKeys[Principal] = RefusedKeys()
AUTH_FAILURES = AuthThrottle()


def clear() -> None:
    """Forget every bucket (tests)."""
    BUCKETS.clear()
    REFUSED_KEYS.clear()
    AUTH_FAILURES.clear()

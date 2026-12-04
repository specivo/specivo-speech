"""Resource ids: UUID version 7 (RFC 9562), made in the application.

Every id a client can see is made here, before the row is inserted: the blob key, the
outbox payload and an idempotent retry all need the id first, and PostgreSQL and SQLite
must behave the same (PostgreSQL 18+ has ``uuidv7()``, SQLite has nothing alike), so no
table has a database default for its id.

Layout of ``new_id()``: 48 bits of Unix milliseconds, the version (7), a 12-bit counter in
``rand_a`` (RFC 9562, section 6.2, method 1), the variant, and 62 random bits. The
counter makes ids of one process strictly increasing, also within one millisecond and
when the clock steps back. On Python 3.14 this can become ``uuid.uuid7()``.
"""

from __future__ import annotations

import secrets
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

_MAX_COUNTER = 0xFFF
_MS_MASK = (1 << 48) - 1
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_lock = threading.Lock()
_last_ms = 0
_counter = 0


def _next_timestamp() -> tuple[int, int]:
    """The millisecond and counter of the next id (call with ``_lock`` held)."""
    global _last_ms, _counter
    now_ms = time.time_ns() // 1_000_000
    if now_ms > _last_ms:
        _last_ms = now_ms
        # Start in the lower half, so a burst within one millisecond has room to count.
        _counter = secrets.randbits(11)
    else:
        _counter += 1
        if _counter > _MAX_COUNTER:
            # More than the counter holds in one millisecond: borrow the next one.
            _last_ms += 1
            _counter = 0
    return _last_ms, _counter


def new_id() -> uuid.UUID:
    """A new UUID version 7, greater than every id this process made before."""
    with _lock:
        ms, counter = _next_timestamp()
    value = (ms & _MS_MASK) << 80
    value |= 0x7 << 76
    value |= counter << 64
    value |= 0b10 << 62
    value |= secrets.randbits(62)
    return uuid.UUID(int=value)


def id_time(value: uuid.UUID) -> datetime:
    """The creation time (millisecond precision, UTC) of a version 7 id."""
    if value.version != 7:
        raise ValueError(f"not a version 7 UUID: {value}")
    return datetime.fromtimestamp((value.int >> 80) / 1000, tz=UTC)


def time_bound(at: datetime, *, after: bool) -> uuid.UUID:
    """A bound for comparing ids with a time, exclusive, exact for any ``at``.

    An id's time is a whole millisecond. ``after=True``: the greatest value of the
    millisecond ``at`` falls in, so ``id > bound`` means "the id's time is later than
    ``at``". ``after=False``: the least value of the first millisecond not before
    ``at``, so ``id < bound`` means "the id's time is earlier than ``at``" (``at`` =
    12:00:00.1235 takes in an id of 12:00:00.123). Not an id itself, only a value to
    compare ids with.
    """
    micros = (at - _EPOCH) // timedelta(microseconds=1)
    ms = micros // 1000 if after else -(-micros // 1000)
    ms = max(0, min(_MS_MASK, ms))
    low = ms << 80
    return uuid.UUID(int=low | ((1 << 80) - 1) if after else low)

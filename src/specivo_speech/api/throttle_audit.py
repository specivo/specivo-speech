"""Audit rows of the failed-key throttle (``auth.throttled``), bounded so a flood of bad
keys cannot flood the audit log.

At most one row per client address bucket (``rate_limit.address_key``) per minute, and at
most ``MAX_ROWS_PER_MINUTE`` rows a minute per process; the rows a full minute would have
written beyond that are counted and written as one ``auth.throttle_suppressed`` row when
the next minute starts. A failed write is logged and never fails the request (the 429
stands either way).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from specivo_speech.api import rate_limit
from specivo_speech.core import logs

log = logging.getLogger(__name__)

WINDOW_SECS = 60.0
MAX_ROWS_PER_MINUTE = 30
_MAX_ADDRESSES = 10_000


@dataclass
class ThrottleAudit:
    """Which throttled requests get an audit row (``admit``); thread-safe."""

    clock: Callable[[], float] = time.monotonic
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _last: dict[str, float] = field(default_factory=dict)
    _window_start: float = -1e18
    _rows: int = 0
    _suppressed: int = 0

    def admit(self, address: str | None) -> tuple[bool, int]:
        """(write a row for this address now, the count of suppressed rows to report first)."""
        now = self.clock()
        bucket = rate_limit.address_key(address)
        with self._lock:
            report = 0
            if now - self._window_start >= WINDOW_SECS:
                report, self._suppressed = self._suppressed, 0
                self._window_start, self._rows = now, 0
                if len(self._last) > _MAX_ADDRESSES:
                    self._last = {k: v for k, v in self._last.items() if now - v < WINDOW_SECS}
            last = self._last.get(bucket)
            if last is not None and now - last < WINDOW_SECS:
                return False, report
            self._last[bucket] = now
            if self._rows >= MAX_ROWS_PER_MINUTE:
                self._suppressed += 1
                return False, report
            self._rows += 1
            return True, report

    def clear(self) -> None:
        with self._lock:
            self._last.clear()
            self._window_start, self._rows, self._suppressed = -1e18, 0, 0


THROTTLE_AUDIT = ThrottleAudit()


async def throttled(address: str | None, wait_secs: int) -> None:
    """Record that ``address`` was refused a key lookup (within the bounds above)."""
    write, suppressed = THROTTLE_AUDIT.admit(address)
    if not write and not suppressed:
        return
    from specivo_speech.store.engine import abegin
    from specivo_speech.store.repos import audit

    entries = []
    if suppressed:
        entries.append(audit.AuditEntry(audit.Action.AUTH_THROTTLE_SUPPRESSED, "system", details={"rows": suppressed}))
    if write:
        entries.append(
            audit.AuditEntry(
                audit.Action.AUTH_THROTTLED,
                "system",
                ip=address,
                request_id=logs.request_id(),
                details={"wait_secs": wait_secs},
            )
        )
    try:
        async with abegin() as conn:
            for entry in entries:
                await conn.run_sync(audit.record, entry)
    except Exception as exc:
        log.warning("Could not write the audit row of a throttled key lookup: %s", type(exc).__name__)

"""A readiness result reused for a short time, probed by one request at a time.

``/readyz`` takes no key, so a flood of calls must not become a flood of database (and
blob store) round trips: each ``ReadyCache`` runs its probe at most once per
``ttl_secs``, and concurrent callers wait for the probe in flight instead of starting
their own. Used by the API's ``/readyz`` and the realtime worker's.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

READY_CACHE_SECS = 2.0


class ReadyCache:
    def __init__(self, probe: Callable[..., Awaitable[bool]], ttl_secs: float = READY_CACHE_SECS) -> None:
        self._probe = probe
        self.ttl_secs = ttl_secs
        self._lock = asyncio.Lock()
        self._result: tuple[float, bool] | None = None

    def clear(self) -> None:
        """Forget the result (tests: each runs in its own event loop, so a new lock too)."""
        self._result = None
        self._lock = asyncio.Lock()

    def _fresh(self) -> bool | None:
        if self._result is not None and time.monotonic() - self._result[0] < self.ttl_secs:
            return self._result[1]
        return None

    async def ready(self, *args: Any) -> bool:
        """The probe's answer (``args`` are passed on), at most ``ttl_secs`` old."""
        cached = self._fresh()
        if cached is not None:
            return cached
        async with self._lock:
            cached = self._fresh()  # probed by the request this one waited for
            if cached is None:
                cached = await self._probe(*args)
                self._result = (time.monotonic(), cached)
            return cached

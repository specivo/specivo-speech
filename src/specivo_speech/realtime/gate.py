"""The gate of a pinned model: one recognition at a time, a bounded waiting room shared
fairly by the tenants, and round-robin hand-off between them.

Each pinned model has a gate of its own; with ``REALTIME_SHARED_GATE`` every pinned model
shares one (``realtime.pinned``), so one recognition runs at a time on the worker.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Hashable
from dataclasses import dataclass


class Busy(Exception):
    """The gate was not taken: the waiting room is full, the wait ran out, or another
    tenant took this request's place in the room."""


@dataclass(eq=False)
class _Waiter:
    """A request in the waiting room: its tenant, its arrival order, and the future the
    gate is handed over on (or refused on, with ``Busy``)."""

    tenant: Hashable | None
    seq: int
    future: asyncio.Future[None]
    # The tenant's turn before this waiter was handed the gate (None: none remembered),
    # restored when it is cancelled before it could use the gate.
    previous_turn: int | None = None


class Gate:
    """One recognition at a time, and a bounded waiting room shared fairly by the tenants.

    - **Admission:** a free gate with nobody waiting is taken at once. Otherwise the request
      waits, at most ``wait_secs`` (and never past its deadline), while fewer than
      ``max_waiting`` requests wait. In a full room a request may take the place of the
      newest waiter of the tenant with the largest share, when that share (its waiters, plus
      one when it holds the gate) is at least two more than the newcomer's: the displaced
      request is refused (``Busy``). So one tenant alone may fill the whole room, but it
      cannot keep another tenant out of it.
    - **Hand-off:** round robin between tenants, not first come first served: the gate goes
      to the waiting tenant served longest ago, and within a tenant to its oldest request.
      Turns are remembered only for the holder and the tenants in the room; a tenant that
      comes back ranks as served at the latest turn forgotten (``_floor``), never ahead of a
      tenant that has kept waiting. It passes straight to the next waiter, so no new request can
      slip in between.

    ``tenant`` is any hashable id (None: an anonymous caller, such as a test). Runs on the
    event loop only: no locks.
    """

    def __init__(self, max_waiting: int, wait_secs: float) -> None:
        self._max_waiting = max_waiting
        self._wait_secs = wait_secs
        self._held = False
        self._holder: Hashable | None = None
        self._queues: dict[Hashable | None, deque[_Waiter]] = {}
        self._served: dict[Hashable | None, int] = {}  # the turn a tenant last got the gate
        self._floor = 0  # the latest turn forgotten: the rank of a tenant without one
        self._turn = 0
        self._seq = 0

    @property
    def waiting(self) -> int:
        return sum(len(q) for q in self._queues.values())

    @property
    def max_waiting(self) -> int:
        return self._max_waiting

    @property
    def busy(self) -> bool:
        return self._held

    async def acquire(self, deadline: float, tenant: Hashable | None = None) -> None:
        """Take the gate or raise Busy. ``deadline`` is a loop.time() value."""
        if not self._held and not self._queues:
            self._take(tenant)
            return
        if not self._make_room(tenant):
            raise Busy()
        loop = asyncio.get_running_loop()
        self._seq += 1
        waiter = _Waiter(tenant, self._seq, loop.create_future())
        self._queues.setdefault(tenant, deque()).append(waiter)
        timeout = min(self._wait_secs, max(0.0, deadline - loop.time()))
        expiry = loop.call_later(timeout, self._refuse, waiter)
        try:
            await waiter.future
        except asyncio.CancelledError:
            self._abandon(waiter)
            raise
        finally:
            expiry.cancel()

    async def try_acquire(self) -> bool:
        """Take the gate only if it is free and nobody waits; never waits, never queues."""
        if self._held or self._queues:
            return False
        self._take(None)
        return True

    def release(self) -> None:
        """Hand the gate to the next waiter (round robin between tenants), or free it."""
        while (waiter := self._next()) is not None:
            self._remove(waiter)
            if not waiter.future.done():  # a cancelled one is skipped
                waiter.previous_turn = self._served.get(waiter.tenant)
                self._take(waiter.tenant)
                waiter.future.set_result(None)
                return
        self._held, self._holder = False, None

    # -- internals ------------------------------------------------------------

    def _take(self, tenant: Hashable | None) -> None:
        self._held, self._holder = True, tenant
        self._turn += 1
        # remembered only for the holder and the tenants waiting: bounded by the room's size
        kept = {t: turn for t, turn in self._served.items() if t in self._queues}
        forgotten = [turn for t, turn in self._served.items() if t not in kept]
        self._floor = max([self._floor, *forgotten])
        self._served = kept
        self._served[tenant] = self._turn

    def _share(self, tenant: Hashable | None) -> int:
        return len(self._queues.get(tenant, ())) + (1 if self._held and self._holder == tenant else 0)

    def _make_room(self, tenant: Hashable | None) -> bool:
        """A free place in the waiting room for ``tenant``, displacing another tenant's
        newest waiter when the room is full and that tenant holds at least two more."""
        if self.waiting < self._max_waiting:
            return True
        others = [t for t in self._queues if t != tenant]
        if not others:
            return False
        largest = max(others, key=self._share)
        if self._share(largest) < self._share(tenant) + 2:
            return False
        self._refuse(self._queues[largest][-1])
        return True

    def _next(self) -> _Waiter | None:
        """The head waiter of the tenant served longest ago, oldest first on a tie."""
        if not self._queues:
            return None
        tenant = min(self._queues, key=lambda t: (self._served.get(t, self._floor), self._queues[t][0].seq))
        return self._queues[tenant][0]

    def _remove(self, waiter: _Waiter) -> None:
        queue = self._queues.get(waiter.tenant)
        if queue is None or waiter not in queue:
            return
        queue.remove(waiter)
        if not queue:
            del self._queues[waiter.tenant]

    def _refuse(self, waiter: _Waiter) -> None:
        """Out of the room with ``Busy``: its wait ran out, or another tenant took its place."""
        self._remove(waiter)
        if not waiter.future.done():
            waiter.future.set_exception(Busy())

    def _abandon(self, waiter: _Waiter) -> None:
        """The waiting request was cancelled: leave the room, or pass on a gate handed over
        just before the cancellation arrived."""
        self._remove(waiter)
        future = waiter.future
        if future.done() and not future.cancelled() and future.exception() is None:
            # handed the gate but never used it: it keeps its earlier turn
            if waiter.previous_turn is None:
                self._served.pop(waiter.tenant, None)
            else:
                self._served[waiter.tenant] = waiter.previous_turn
            self.release()

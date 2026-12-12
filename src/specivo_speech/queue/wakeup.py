"""How an idle worker waits for work: a notification, or the next poll.

``Waiter.wait(timeout, shutdown)`` returns when a job may be claimable (True), when the
poll interval ran out, or when shutdown was requested (False). The PostgreSQL waiter
listens for the pool's notifications (``store.notify``); if listening fails (no
connection, a transaction pooler) it waits out the interval and tries again on the next
call, so the worker never spins. ``QueueConfig.listen`` is off (polling only) with
``QUEUE_LISTEN=false``, and by default behind a transaction pooler
(``DATABASE_POOLER=transaction``), where LISTEN cannot work: it would register on whichever
server connection ran it, and the notifications would never reach this worker.
On SQLite (the local profile) the worker is a thread of the process that queues the jobs and
is woken inside it (``store.notify.InProcessWakeups``).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Sequence
from typing import Protocol

from sqlalchemy import Engine

from specivo_speech.core.error_text import safe_error
from specivo_speech.queue.config import QueueConfig
from specivo_speech.store.notify import WAKEUPS, InProcessWakeups, PgListener

log = logging.getLogger("daemon.wakeup")

# A notification wait is cut into slices this long, so a shutdown is seen promptly.
_SLICE_SECS = 0.5


class Waiter(Protocol):
    def wait(self, timeout: float, shutdown: threading.Event) -> bool: ...

    def close(self) -> None: ...


class PollingWaiter:
    """No notifications: sleep until the next poll (or shutdown)."""

    def wait(self, timeout: float, shutdown: threading.Event) -> bool:
        shutdown.wait(timeout)
        return False

    def close(self) -> None:
        pass


class ListeningWaiter:
    """Wait for a notification on the pools' channels, at most ``timeout``."""

    def __init__(self, listener: PgListener) -> None:
        self._listener = listener
        self._warned = False

    def wait(self, timeout: float, shutdown: threading.Event) -> bool:
        deadline = time.monotonic() + timeout
        while not shutdown.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                if self._listener.wait(min(remaining, _SLICE_SECS)):
                    return True
            except Exception as exc:
                self._not_listening(exc)
                shutdown.wait(max(0.0, deadline - time.monotonic()))
                return False
            self._warned = False
        return False

    def _not_listening(self, exc: BaseException) -> None:
        if not self._warned:
            log.warning("Cannot listen for new jobs (%s); polling until it works", safe_error(exc))
            self._warned = True

    def close(self) -> None:
        self._listener.close()


class LocalWaiter:
    """Wait for a wake-up of the pools inside this process, at most ``timeout``."""

    def __init__(self, pools: Sequence[str], wakeups: InProcessWakeups = WAKEUPS) -> None:
        self._wakeups = wakeups
        self._seen = wakeups.seen(pools)

    def wait(self, timeout: float, shutdown: threading.Event) -> bool:
        deadline = time.monotonic() + timeout
        while not shutdown.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            now = self._wakeups.wait(self._seen, min(remaining, _SLICE_SECS))
            if now is not None:
                self._seen = now
                return True
        return False

    def close(self) -> None:
        pass


# How a worker is woken, per database (``QUEUE_LISTEN=false``: not at all, it polls).
_WAITERS: dict[str, Callable[[QueueConfig, Engine], Waiter]] = {
    "postgresql": lambda config, engine: ListeningWaiter(PgListener(engine, config.pools)),
    "sqlite": lambda config, engine: LocalWaiter(config.pools),
}


def make_waiter(config: QueueConfig, engine: Engine) -> Waiter:
    """The waiter of the engine's database when ``config.listen``, else polling (no listener
    connection is opened then)."""
    make = _WAITERS.get(engine.dialect.name) if config.listen else None
    return PollingWaiter() if make is None else make(config, engine)

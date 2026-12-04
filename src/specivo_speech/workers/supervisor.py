"""Run one job in a thread of its own and watch it: lease loss, shutdown, grace period.

The job runs in a ``JobThread``; the worker's main thread supervises it. A stop request
(``StopSignal``) is seen by the job at its next safe point (``StopSignal.check()``
before a slow step starts), which raises ``StopRequested``. A step already running
(a transcription) is not interrupted: on shutdown the supervisor gives it
``WORKER_SHUTDOWN_GRACE_SECS`` to finish, then gives up on it (``ABANDONED``); the
caller hands the job back and the process exits, which ends the thread.
"""

from __future__ import annotations

import enum
import threading
import time
from collections.abc import Callable

LEASE_LOST = "lease_lost"
SHUTDOWN = "shutdown"

# How often the supervisor looks at the job, the lease and the shutdown flag.
_TICK_SECS = 0.2


class StopRequested(Exception):
    """The job stopped at a safe point because the worker asked it to."""


class StopSignal:
    """A stop request with its first reason (``LEASE_LOST`` or ``SHUTDOWN``)."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self.reason: str | None = None
        self._lock = threading.Lock()

    def request(self, reason: str) -> None:
        with self._lock:
            if self.reason is None:
                self.reason = reason
            self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        """A safe point: raise ``StopRequested`` when a stop was requested."""
        if self._event.is_set():
            raise StopRequested(self.reason or "")


class JobThread:
    """``target(stop)`` in a daemon thread; ``error`` holds what it raised, if anything."""

    def __init__(self, target: Callable[[StopSignal], None], name: str) -> None:
        self.stop = StopSignal()
        self.error: BaseException | None = None
        self._target = target
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def _run(self) -> None:
        try:
            self._target(self.stop)
        except BaseException as exc:
            self.error = exc

    def start(self) -> None:
        self._thread.start()

    def join(self, timeout: float) -> bool:
        """Wait up to ``timeout``; True when the job is done."""
        self._thread.join(timeout)
        return not self._thread.is_alive()


class Ending(enum.Enum):
    FINISHED = "finished"  # the job's thread ended (success, failure or a stop)
    ABANDONED = "abandoned"  # shutdown grace ran out with the job still running


def supervise(job: JobThread, lost: threading.Event, shutdown: threading.Event, grace_secs: float) -> Ending:
    """Wait for ``job``; ask it to stop on a lost lease or a shutdown; give up after the
    shutdown grace period."""
    deadline: float | None = None
    while not job.join(_TICK_SECS):
        if lost.is_set():
            job.stop.request(LEASE_LOST)
        if shutdown.is_set():
            if deadline is None:
                deadline = time.monotonic() + grace_secs
                job.stop.request(SHUTDOWN)
            elif time.monotonic() >= deadline:
                return Ending.ABANDONED
    return Ending.FINISHED

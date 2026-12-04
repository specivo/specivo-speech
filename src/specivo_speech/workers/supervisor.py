"""Run one job in a thread of its own and watch it: lease loss, shutdown, grace period.

The job runs in a ``JobThread``; the worker's main thread supervises it. A stop request
(``StopSignal``) is seen by the job at its next safe point (``StopSignal.check()``
before a slow step starts), which raises ``StopRequested``. A step already running
(a model load, a transcription) is not interrupted: on shutdown the supervisor gives
the job ``WORKER_SHUTDOWN_GRACE_SECS`` to end. A job that is already finishing (its
transcription is done, it is storing the result) gets up to
``WORKER_FINISH_GRACE_SECS`` more. Then the supervisor gives up on it (``ABANDONED``);
the caller hands the job back and the process exits, which ends the thread. A second
signal (``hurry``) gives up at once.
"""

from __future__ import annotations

import enum
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

LEASE_LOST = "lease_lost"
SHUTDOWN = "shutdown"

# How often the supervisor looks at the job, the lease and the shutdown flag.
_TICK_SECS = 0.2


class StopRequested(Exception):
    """The job stopped at a safe point because the worker asked it to."""


class StopSignal:
    """A stop request with its first reason (``LEASE_LOST`` or ``SHUTDOWN``), and the
    job's report that it is finishing."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self.reason: str | None = None
        self._lock = threading.Lock()
        self.finishing = threading.Event()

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

    def check_lease(self) -> None:
        """A safe point while finishing: stop only when the lease is lost (a shutdown
        lets a finishing job store its result)."""
        if self.reason == LEASE_LOST:
            raise StopRequested(LEASE_LOST)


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

    def join(self, timeout: float | None) -> bool:
        """Wait up to ``timeout`` (None: until it ends); True when the job is done."""
        self._thread.join(timeout)
        return not self._thread.is_alive()


class Ending(enum.Enum):
    FINISHED = "finished"  # the job's thread ended (success, failure or a stop)
    ABANDONED = "abandoned"  # shutdown grace ran out with the job still running


@dataclass(frozen=True)
class Grace:
    """How long a job may run on after a shutdown request."""

    shutdown_secs: float
    finish_secs: float = 0.0


def supervise(
    job: JobThread,
    lost: Callable[[], bool],
    shutdown: threading.Event,
    grace: Grace,
    hurry: threading.Event | None = None,
) -> Ending:
    """Wait for ``job``; ask it to stop on a lost lease (``lost()``) or a shutdown; give
    up after the grace period (longer for a job that is finishing), or at once on
    ``hurry``."""
    hurry = hurry or threading.Event()
    deadline: float | None = None
    extended = False
    while not job.join(_TICK_SECS):
        if lost():
            job.stop.request(LEASE_LOST)
        if not shutdown.is_set():
            continue
        if deadline is None:
            deadline = time.monotonic() + grace.shutdown_secs
            job.stop.request(SHUTDOWN)
        if hurry.is_set():
            return Ending.ABANDONED
        if time.monotonic() < deadline:
            continue
        if job.stop.finishing.is_set() and not extended:
            deadline += grace.finish_secs
            extended = True
            continue
        return Ending.ABANDONED
    return Ending.FINISHED

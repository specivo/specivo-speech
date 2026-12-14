"""What every process starts with: its metrics, tracing and probe server.

``start(process, settings, ready)`` is called once at the start of the API, the realtime
worker, the daemon and the housekeeper (``process``: ``api``, ``realtime``, ``housekeeper``,
or a worker's ``core.pools.process_name``); ``Observed.stop()`` at their end flushes spans and closes the server.
The log lines are set up before, by each command's entry point (``core.logs.configure``),
so the start's own lines already have their format.

``Liveness`` is the readiness of a process without an HTTP API of its own (the daemon,
the housekeeper): ready once registered and while its last heartbeat succeeded within
``max_age_secs``. ``HEARTBEATS`` is the process's own: the worker's row writes call
``HEARTBEATS.beat()`` (``queue.claims``, the housekeeper's loop).
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass

from specivo_speech.core import metrics, probe_server, tracing
from specivo_speech.core.release import release_version
from specivo_speech.core.settings_observability import ObservabilitySettings


@dataclass
class Observed:
    server: probe_server.ProbeServer | None

    def stop(self) -> None:
        if self.server is not None:
            self.server.stop()
        tracing.shutdown()


def drop_empty_otel_variables(environ: MutableMapping[str, str] = os.environ) -> None:
    """An empty ``OTEL_*`` variable is a value to the OpenTelemetry SDK (an empty endpoint), so
    the variables set to nothing are removed: the SDK then sees them unset."""
    for name in [name for name, value in environ.items() if name.startswith("OTEL_") and value == ""]:
        del environ[name]


def start(process: str, settings: ObservabilitySettings, ready: Callable[[], bool] = lambda: True) -> Observed:
    """Metrics and tracing; then the probe server (``METRICS_PORT``)."""
    drop_empty_otel_variables()
    metrics.configure(tenant_label=settings.metrics_tenant_label)
    metrics.started(process, release_version())
    tracing.setup(process, settings)
    return Observed(probe_server.start(settings.metrics_host, settings.metrics_port, ready))


class Liveness:
    """Registered, and the last heartbeat within ``max_age_secs``."""

    def __init__(self, max_age_secs: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.max_age_secs = max_age_secs
        self._clock = clock
        self._last: float | None = None
        self._lock = threading.Lock()

    def beat(self) -> None:
        """A heartbeat (or the registration) succeeded."""
        with self._lock:
            self._last = self._clock()

    def stopped(self) -> None:
        with self._lock:
            self._last = None

    def ready(self) -> bool:
        with self._lock:
            return self._last is not None and self._clock() - self._last <= self.max_age_secs


# The process's worker row: registered and heartbeating (the daemon sets its lease as the age).
HEARTBEATS = Liveness(90.0)

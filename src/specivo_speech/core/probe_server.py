"""A process's own small HTTP server: ``/metrics``, ``/healthz`` and ``/readyz``, no key.

Started by every process when ``METRICS_PORT`` is set (0, the default, starts none), in a
thread of its own, on ``METRICS_HOST`` (the loopback by default). It is apart from the
API's port, so a Prometheus inside the deployment's network scrapes it without a key and
the public port never shows it.

- ``GET /metrics``: the process's metrics (``core.metrics``), Prometheus text format.
- ``GET /healthz``: 200 ``ok`` while the process runs.
- ``GET /readyz``: 200 ``ready`` when the process's own check passes, else 503
  ``not ready``: the daemon and the housekeeper are registered and their last heartbeat
  succeeded within a lease; the API and the realtime worker answer as their own
  ``/readyz`` does on the main port. Never a detail of why.

Every other path or method is 404 or 405. Nothing is logged per request.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from specivo_speech.core import metrics

log = logging.getLogger("probe_server")

Ready = Callable[[], bool]


class _Handler(BaseHTTPRequestHandler):
    server_version = "specivo-speech"
    timeout = 5  # a client that sends nothing more is dropped
    sys_version = ""
    ready: Ready = staticmethod(lambda: True)

    def do_GET(self) -> None:  # noqa: N802 (the stdlib's name)
        path = self.path.split("?", 1)[0]
        if path == "/metrics":
            self._answer(200, metrics.render(), metrics.CONTENT_TYPE)
        elif path == "/healthz":
            self._answer(200, b"ok\n")
        elif path == "/readyz":
            ok = self._is_ready()
            self._answer(200 if ok else 503, b"ready\n" if ok else b"not ready\n")
        else:
            self._answer(404, b"not found\n")

    def do_POST(self) -> None:  # noqa: N802
        self._answer(405, b"method not allowed\n")

    do_PUT = do_DELETE = do_PATCH = do_POST

    def _is_ready(self) -> bool:
        try:
            return bool(type(self).ready())
        except Exception as exc:
            log.warning("Readiness check failed: %s", type(exc).__name__)
            return False

    def _answer(self, status: int, body: bytes, content_type: str = "text/plain; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (the stdlib's name)
        """No line per request."""


class ProbeServer:
    """The server and its thread; ``stop()`` closes it."""

    def __init__(self, host: str, port: int, ready: Ready) -> None:
        handler = type("ProbeHandler", (_Handler,), {"ready": staticmethod(ready)})
        self._server = ThreadingHTTPServer((host, port), handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, name="probe-server", daemon=True)

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def start(self) -> ProbeServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def start(host: str, port: int, ready: Ready) -> ProbeServer | None:
    """The server on ``host:port`` (None when ``port`` is 0). A port in use stops the start
    (``OSError``), as the API's own port does."""
    if port <= 0:
        return None
    server = ProbeServer(host, port, ready).start()
    log.info("Metrics and probes on %s:%d (/metrics, /healthz, /readyz)", host, server.port)
    return server

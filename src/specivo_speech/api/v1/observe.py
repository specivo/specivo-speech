"""What one HTTP request leaves behind: its metrics, its span, its log context.

``observed(scope, request_id)`` wraps a request in ``api.v1.http.RequestContext`` (API
and realtime worker alike):

- the log lines written while it runs carry its ``request_id`` (``core.logs``);
- a job it creates stores the ``traceparent`` to continue: the request's span's with
  tracing on, else the client's own valid header (``core.tracing``);
- with tracing on it is a server span ``HTTP <method>`` continuing the client's
  ``traceparent``, with the route template and the status;
- ``speech_http_requests_total`` and ``speech_http_request_seconds`` by route template
  (``unmatched`` for a path no route has), method and status.

The route is the template (``/v1/jobs/{job_id}``), never the path, so no id becomes a
label.
"""

from __future__ import annotations

import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

from starlette.types import Scope

from specivo_speech.core import logs, metrics, tracing

UNMATCHED = "unmatched"
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


@dataclass
class Exchange:
    """The answer's status, as the response starts."""

    status: int = 500


def route_template(scope: Scope) -> str:
    """The matched route's full template (``/v1/jobs/{job_id}``). FastAPI puts the route as
    declared in ``scope["route"]`` (its path without an including router's prefix) and the
    route as included, with the full template, in its effective route context."""
    effective = scope.get("fastapi", {}).get("effective_route_context")
    template = getattr(effective, "path_format", None)
    if not template:
        route = scope.get("route")
        template = getattr(route, "path_format", None) or getattr(route, "path", None)
    return metrics.label(template) if template else UNMATCHED


def header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", ()):
        if key == name:
            return value.decode("latin-1")
    return None


@contextmanager
def observed(scope: Scope, request_id: str) -> Generator[Exchange]:
    method = scope.get("method", "GET")
    method = method if method in _METHODS else metrics.OTHER
    exchange = Exchange()
    started = time.perf_counter()
    rid_token = logs.set_request_id(request_id)
    parent = tracing.valid_traceparent(header(scope, b"traceparent"))
    trace_token = tracing.with_incoming(parent)
    try:
        with tracing.span(f"HTTP {method}", parent=parent, server=True) as span:
            span.set("http.request.method", method)
            span.set("request.id", request_id)
            try:
                yield exchange
            finally:
                route = route_template(scope)
                span.set("http.route", route)
                span.set("http.response.status_code", exchange.status)
                labels = (route, method, str(exchange.status))
                metrics.HTTP_REQUESTS.labels(*labels).inc()
                metrics.HTTP_SECONDS.labels(*labels).observe(time.perf_counter() - started)
    finally:
        tracing.reset_incoming(trace_token)
        logs.reset_request_id(rid_token)

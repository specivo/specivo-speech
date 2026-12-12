"""OpenTelemetry spans, optional: the ``otel`` extra and ``OTEL_ENABLED=true``.

Without them every function here is a cheap no-op and nothing of OpenTelemetry is
imported. With them (``setup`` at the process's start) the process exports its spans over
OTLP/HTTP; the exporter reads its own ``OTEL_EXPORTER_OTLP_*`` variables (endpoint,
headers). ``OTEL_ENABLED=true`` without the extra stops the start with a message.

Spans:

- ``HTTP <method>`` (server) for each request of the API and the realtime worker,
  continuing the client's W3C ``traceparent`` when it sends a valid one;
- ``job`` for each claim of a job by a worker, a child of the request that created the
  job (its ``traceparent`` is stored on the job row, ``jobs.trace_parent``), hours later
  if need be; under it one ``stage`` span per stage that runs, ``model.load`` and
  ``media.tool``;
- ``webhook.delivery`` (client) for each attempt to deliver a webhook, in the trace of the
  job it is about. The receiver is a third party: it gets no ``traceparent``.

A job stores the ``traceparent`` to continue also when this API process traces nothing:
the client's own one, so the workers' spans still join the client's trace.

Span attributes follow the logging rule: only the keys of ``ATTRIBUTES``, with numbers,
booleans or id-shaped strings as values; anything else is dropped. Exceptions are
recorded by type only (``error.type``), never with their message.
"""

from __future__ import annotations

import contextvars
import re
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, Literal

from specivo_speech.core.settings_base import ConfigurationError
from specivo_speech.core.settings_observability import ObservabilitySettings

_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")
_ID_VALUE = re.compile(r"^[A-Za-z0-9_.:@/{}+-]{1,128}$")

# The span attributes there may be (the logging rule: ids, codes, sizes, durations).
ATTRIBUTES = frozenset(
    {
        "http.request.method",
        "http.route",
        "http.response.status_code",
        "request.id",
        "job.id",
        "job.type",
        "job.pool",
        "job.attempt",
        "tenant.id",
        "stage",
        "model.id",
        "device",
        "audio.ms",
        "outcome",
        "error.code",
        "error.type",
        "media.operation",
        "media.result",
        "webhook.delivery.id",
        "webhook.endpoint.id",
        "webhook.event.type",
        "webhook.attempt",
    }
)

# The traceparent a job created now should carry (set per request by the API).
_incoming: contextvars.ContextVar[str | None] = contextvars.ContextVar("speech_traceparent", default=None)


# Who the span is for: a step inside the process, an answered request, a call to another service.
Kind = Literal["internal", "server", "client"]


class _State:
    tracer: Any = None
    propagator: Any = None
    provider: Any = None


_state = _State()


def valid_traceparent(value: str | None) -> str | None:
    """``value`` when it is a W3C ``traceparent`` of version 00 with non-zero ids, else None."""
    if not value:
        return None
    value = value.strip()
    match = _TRACEPARENT.match(value)
    if match is None or set(match.group(1)) == {"0"} or set(match.group(2)) == {"0"}:
        return None
    return value


def setup(process: str, settings: ObservabilitySettings) -> bool:
    """Start exporting spans when ``OTEL_ENABLED`` is on; True when tracing is on."""
    if not settings.otel_enabled:
        return False
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        raise ConfigurationError(
            "OTEL_ENABLED=true needs the OpenTelemetry extra: install specivo-speech[otel], or set OTEL_ENABLED=false"
        ) from None
    provider = _provider(TracerProvider, settings.otel_service_name or f"specivo-speech-{process}")
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    use_provider(provider)
    return True


def _provider(provider_type: Any, service_name: str) -> Any:
    from opentelemetry.sdk.resources import Resource

    return provider_type(resource=Resource.create({"service.name": service_name}))


def use_provider(provider: Any) -> None:
    """Trace with ``provider`` (``setup``; tests give one with an in-memory exporter)."""
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    _state.provider = provider
    _state.tracer = provider.get_tracer("specivo_speech")
    _state.propagator = TraceContextTextMapPropagator()


def shutdown() -> None:
    """Flush the spans not yet exported and stop tracing (the process stops)."""
    provider, _state.provider, _state.tracer, _state.propagator = _state.provider, None, None, None
    if provider is not None:
        provider.shutdown()


def enabled() -> bool:
    return _state.tracer is not None


def _safe(key: str, value: object) -> bool:
    if key not in ATTRIBUTES or value is None:
        return False
    if isinstance(value, bool | int | float):
        return True
    return isinstance(value, str) and bool(_ID_VALUE.match(value))


class Span:
    """What the code may do with a span: set an allowed attribute, record an error's type."""

    def __init__(self, span: Any = None) -> None:
        self._span = span

    def set(self, key: str, value: object) -> None:
        if self._span is not None and _safe(key, value):
            self._span.set_attribute(key, value)

    def failed(self, error: BaseException, code: str | None = None) -> None:
        if self._span is None:
            return
        from opentelemetry.trace import Status, StatusCode

        self.set("error.type", type(error).__name__)
        self.set("error.code", code)
        self._span.set_status(Status(StatusCode.ERROR, type(error).__name__))

    def refused(self, code: str) -> None:
        """Ended with an error code and no exception."""
        if self._span is None:
            return
        from opentelemetry.trace import Status, StatusCode

        self.set("error.code", code)
        self._span.set_status(Status(StatusCode.ERROR, code))


@contextmanager
def span(name: str, *, parent: str | None = None, kind: Kind = "internal", **attributes: object) -> Generator[Span]:
    """A span (a no-op without tracing). ``parent``: a ``traceparent`` to continue (a
    stored job's, a request's header); else the current span's child. Attribute keys are
    written with ``_`` for ``.`` (``job_id`` is ``job.id``)."""
    tracer = _state.tracer
    if tracer is None:
        yield Span()
        return
    from opentelemetry.trace import SpanKind

    context = _state.propagator.extract({"traceparent": parent}) if valid_traceparent(parent) else None
    # Neither the exception (an event) nor its message (the status description) is
    # recorded: either could quote content. ``failed`` records the type.
    start = tracer.start_as_current_span
    with start(
        name, context=context, kind=SpanKind[kind.upper()], record_exception=False, set_status_on_exception=False
    ) as current:
        handle = Span(current)
        for key, value in attributes.items():
            handle.set(key.replace("_", "."), value)
        try:
            yield handle
        except BaseException as exc:
            handle.failed(exc)
            raise


def current_traceparent() -> str | None:
    """The ``traceparent`` a job created now carries: the current span's when tracing
    is on, else the one the request came with (``with_incoming``), else None."""
    if _state.tracer is not None:
        carrier: dict[str, str] = {}
        _state.propagator.inject(carrier)
        if found := valid_traceparent(carrier.get("traceparent")):
            return found
    return _incoming.get()


def with_incoming(value: str | None) -> contextvars.Token[str | None]:
    """The request's ``traceparent`` (validated; an invalid one is ignored)."""
    return _incoming.set(valid_traceparent(value))


def reset_incoming(token: contextvars.Token[str | None]) -> None:
    _incoming.reset(token)

"""The log lines of every process: one configuration, the request and job they belong to.

``configure(process, settings)`` replaces each process's own ``logging.basicConfig``:

- ``LOG_FORMAT=text`` (the default): ``<time> [<LEVEL>] <logger>: <message>``, then
  `` request_id=... job_id=...`` when the line belongs to one;
- ``LOG_FORMAT=json``: one JSON object per line with ``time``, ``level``, ``logger``,
  ``process``, ``message``, ``request_id``, ``job_id`` (when set) and ``exc_type`` (the
  exception's type for a line with a traceback; the traceback itself is in ``exc``).

A traceback is written without the exceptions' messages in both formats
(``stack_without_messages``), whoever logs it. uvicorn's lines: ``core.server_logs``.

The request id is set by the API's request middleware (``api.v1.http``), the job id by
the worker for the thread that runs the job (``bind_job``). Both live in context
variables, so a line written anywhere below them carries them without being passed down.

What a line may hold is the rule of the security design: ids, model ids, durations, sizes,
status and error codes. Never audio, transcript text, hints, client file names,
``metadata`` or ``client_ref`` values, or full URLs; of an exception, what
``core.error_text.safe_error`` says. ``tests/test_no_content_in_logs.py``
runs a job, a recognize call, webhook delivery and the sweeps with marked content and
fails when a mark reaches any log record.
"""

from __future__ import annotations

import contextvars
import copy
import json
import logging
import sys
import threading
import traceback
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

from specivo_speech.core import error_text
from specivo_speech.core.settings_observability import ObservabilitySettings

_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("speech_request_id", default=None)
_job_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("speech_job_id", default=None)

_log = logging.getLogger("process")

TEXT_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


def set_request_id(request_id: str | None) -> contextvars.Token[str | None]:
    return _request_id.set(request_id)


def reset_request_id(token: contextvars.Token[str | None]) -> None:
    _request_id.reset(token)


def request_id() -> str | None:
    return _request_id.get()


@contextmanager
def bind_job(job_id: object) -> Generator[None]:
    """Lines written inside carry ``job_id`` (in this thread or task only)."""
    token = _job_id.set(str(job_id))
    try:
        yield
    finally:
        _job_id.reset(token)


class ContextFilter(logging.Filter):
    """Puts ``request_id`` and ``job_id`` (None when unset) on every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "request_id"):
            record.request_id = _request_id.get()
        if not hasattr(record, "job_id"):
            record.job_id = _job_id.get()
        return True


class MessagelessFormatter(logging.Formatter):
    """Writes a record's traceback without the exceptions' messages."""

    def formatException(self, ei: Any) -> str:  # noqa: N802 (logging's name)
        return stack_without_messages(ei[1]).rstrip("\n") if ei[1] is not None else ""

    def format(self, record: logging.LogRecord) -> str:
        # logging keeps a formatted traceback on the record for the next handler: never take
        # another formatter's.
        kept, record.exc_text = record.exc_text, None
        try:
            return super().format(record)
        finally:
            record.exc_text = kept


class TextFormatter(MessagelessFormatter):
    def __init__(self) -> None:
        super().__init__(TEXT_FORMAT)

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        context = [f"{name}={value}" for name in ("request_id", "job_id") if (value := getattr(record, name, None))]
        if not context:
            return line
        head, _, rest = line.partition("\n")
        return f"{head} {' '.join(context)}" + (f"\n{rest}" if rest else "")


class JsonFormatter(MessagelessFormatter):
    """One JSON object per line."""

    def __init__(self, process: str) -> None:
        super().__init__()
        self.process = process

    def format(self, record: logging.LogRecord) -> str:
        event: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "process": self.process,
            "message": record.getMessage(),
        }
        for name in ("request_id", "job_id"):
            if value := getattr(record, name, None):
                event[name] = value
        if record.exc_info and record.exc_info[0] is not None:
            event["exc_type"] = record.exc_info[0].__name__
            event["exc"] = self.formatException(record.exc_info)
        return json.dumps(event, ensure_ascii=False, default=str)


class AsyncioFilter(logging.Filter):
    """asyncio's report of an error nobody handled ("Task exception was never retrieved", an
    exception in a callback) goes on with the ``repr`` of the task, its exception's message
    included: the first line stays, without a callback's arguments, and the traceback."""

    def filter(self, record: logging.LogRecord) -> bool | logging.LogRecord:
        if record.name != "asyncio" or record.levelno < logging.ERROR:
            return True
        first = record.getMessage().partition("\n")[0]
        if first.startswith("Exception in callback "):
            first = first.partition("(")[0]
        shown = copy.copy(record)  # other handlers keep the record as it is
        shown.msg, shown.args = first, None
        return shown


# Libraries that log requests with their URLs, headers and signatures at DEBUG.
_NEVER_DEBUG = ("boto3", "botocore", "s3transfer", "urllib3")


class _Handler(logging.StreamHandler):
    """The handler ``configure`` installs (so a second call replaces it)."""


def configure(process: str, settings: ObservabilitySettings) -> None:
    """The root logger of the process: one handler on standard error with the chosen
    format and level. Called once at the start of every process (again replaces it).
    An exception nothing catches, in any thread, is a log line too."""
    handler = _Handler(sys.stderr)
    handler.setFormatter(JsonFormatter(process) if settings.log_format == "json" else TextFormatter())
    handler.addFilter(ContextFilter())
    handler.addFilter(AsyncioFilter())
    root = logging.getLogger()
    for old in [h for h in root.handlers if isinstance(h, _Handler)]:
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(settings.log_level)
    for name in _NEVER_DEBUG:
        logging.getLogger(name).setLevel(max(root.level, logging.INFO))
    sys.excepthook = _uncaught
    threading.excepthook = _uncaught_in_thread


def _uncaught(kind: type[BaseException], error: BaseException, trace: TracebackType | None) -> None:
    """``sys.excepthook``: the interpreter still ends with its own exit code."""
    if issubclass(kind, KeyboardInterrupt):
        sys.__excepthook__(kind, error, trace)
        return
    _log.critical("Uncaught exception: the process ends", exc_info=(kind, error, trace))


def _uncaught_in_thread(args: threading.ExceptHookArgs) -> None:
    if issubclass(args.exc_type, SystemExit):
        return
    error = args.exc_value if args.exc_value is not None else args.exc_type()
    name = args.thread.name if args.thread is not None else "unknown"
    _log.critical("Uncaught exception: thread %s ends", name, exc_info=(args.exc_type, error, args.exc_traceback))


def stack_without_messages(error: BaseException) -> str:
    """The traceback of ``error`` and the exceptions it was raised from, with each
    exception's type and code in place of its message (``core.error_text``): an engine's or
    a tool's message can quote what it was working on (transcript text, a file's tags), the
    frames cannot."""
    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and all(current is not seen for seen in chain):
        chain.append(current)
        current = current.__cause__ or current.__context__
    parts: list[str] = []
    for exc in reversed(chain):
        if parts:
            parts.append("\nwhich led to:\n")
        parts += traceback.format_tb(exc.__traceback__)
        parts.append(f"{type(exc).__module__}.{type(exc).__qualname__}{error_text.detail(exc)}\n")
    return "".join(parts)

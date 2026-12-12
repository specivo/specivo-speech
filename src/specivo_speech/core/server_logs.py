"""The log lines of uvicorn, for the processes that serve HTTP (API, realtime, local).

uvicorn configures its own loggers from the ``log_config`` it is given:

- ``LOG_FORMAT=json``: they get no handler of their own, so their lines (start and stop, the
  access log, an unexpected error) reach the process's handler (``core.logs``) and are JSON
  objects like every other line, with the request id where there is one;
- ``LOG_FORMAT=text``: uvicorn's own format and streams, with tracebacks written as ours are,
  without the exceptions' messages.

Either way their level stays INFO (``LOG_LEVEL`` is for the service's own lines) and the query
string is cut from every path they log: list filters such as ``client_ref`` are the client's
data. Needs uvicorn (the ``server`` extra).
"""

from __future__ import annotations

import copy
import logging
from typing import Any

from uvicorn.config import LOGGING_CONFIG
from uvicorn.logging import DefaultFormatter

from specivo_speech.core.logs import MessagelessFormatter
from specivo_speech.core.settings_observability import ObservabilitySettings


class NoQueryString(logging.Filter):
    """Cuts the query string from the request targets among a line's arguments: the access log's, and the
    one of a refused WebSocket request, which uvicorn writes to its error log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_path_only(arg) for arg in record.args)
        return True


def _path_only(arg: object) -> object:
    # Every string, not only those that look like a path: a request may name ``*`` or a whole URL.
    return arg.split("?", 1)[0] if isinstance(arg, str) else arg


class ServerFormatter(MessagelessFormatter, DefaultFormatter):
    """uvicorn's text format; tracebacks without the exceptions' messages."""


def uvicorn_log_config(settings: ObservabilitySettings, *, reload: bool = False) -> dict[str, Any]:
    """``log_config`` for ``uvicorn.run`` and ``uvicorn.Config``. With ``reload`` (development)
    the app runs in a process of its own that has no handler of ours: uvicorn's own format."""
    config = copy.deepcopy(LOGGING_CONFIG)
    config["formatters"]["default"]["()"] = ServerFormatter
    if settings.log_format == "json" and not reload:
        loggers: dict[str, dict[str, Any]] = {name: {"handlers": [], "level": "INFO"} for name in config["loggers"]}
        config |= {"handlers": {}, "loggers": loggers}
    config["filters"] = {"no_query_string": {"()": NoQueryString}}
    for name in ("uvicorn.error", "uvicorn.access"):  # where each line is written: a filter is not inherited
        config["loggers"][name]["filters"] = ["no_query_string"]
    return config

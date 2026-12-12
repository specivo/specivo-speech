"""What a log line may say about an exception: its type and a code, not its message.

An exception's message can quote what the code was working on: a database error the failing row,
a storage error the object's key or its URL, a tool's error the file's tags, an engine's the
transcript. ``safe_error(exc)`` is the one way to put an exception into a log line:

- the exception's type, always;
- a code from a fixed set, when there is one: the SQLSTATE or SQLite's error name, the kind of
  a failed database connection (``_PHRASES``: our words, matched against the driver's text), the
  S3 error code and HTTP status, the name of an operating system error (``ENOSPC``), the code
  of one of our own errors;
- the message only of an ``OwnMessage``: a class whose every message we write ourselves;
- the same of the error it was raised from, when it says no more than its type.

``tests/test_log_calls.py`` fails on a log call that writes an exception any other way.
"""

from __future__ import annotations

import errno
import re
from collections.abc import Iterator

_MAX_CAUSES = 3
_CODE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SQLSTATE = re.compile(r"^[0-9A-Z]{5}$")

# Failures a library tells apart only in its text (libpq gives a failed connection no SQLSTATE):
# the first phrase found gives the word; the text itself is never shown. The phrases are
# English: a server or a libpq that speaks another language gives no word.
_PHRASES = (
    ("password authentication failed", "auth_failed"),
    ("no password supplied", "no_password"),
    ("permission denied for database", "no_connect_right"),
    ("no pg_hba.conf entry", "refused_by_pg_hba"),
    ("certificate", "tls"),  # before "does not exist": a missing certificate file
    ("could not translate host name", "name_resolution"),
    ("failed to resolve host", "name_resolution"),
    ("too many clients", "too_many_connections"),
    ("too many connections", "too_many_connections"),
    ("remaining connection slots", "too_many_connections"),
    ("is starting up", "starting_up"),
    ("is shutting down", "shutting_down"),
    ("server closed the connection", "connection_lost"),
    ("connection is lost", "connection_lost"),
    ("connection is closed", "connection_lost"),
    ("does not exist", "no_such_database_or_role"),
    # After what a server answered: a host with several addresses (localhost) fails once for each,
    # in one text, and the answer is what helps.
    ("connection refused", "connection_refused"),
    ("timeout expired", "timeout"),
    ("timed out", "timeout"),
    ("no route to host", "network_unreachable"),
    ("network is unreachable", "network_unreachable"),
    ("no such file or directory", "no_such_socket"),  # host is a Unix socket's directory
    ("ssl", "tls"),
)


class OwnMessage(Exception):  # noqa: N818 (a marker, never raised itself)
    """Base of the errors whose messages may be logged: each is written in this repository from
    settings (the operator's paths among them), model ids, sizes and codes. Never give it to an
    error that takes a tool's or an engine's text, an API key, a blob's key, a URL or anything
    a client sent."""


def safe_error(exc: BaseException) -> str:
    """``exc`` for a log line: ``OperationalError (AdminShutdown, SQLSTATE 57P01)``,
    ``ClientError (SlowDown, HTTP 503)``, ``OSError (ENOSPC)``, ``BlobError from OSError (EIO)``."""
    parts: list[str] = []
    current: BaseException | None = exc
    while current is not None and len(parts) < _MAX_CAUSES:
        said = detail(current)
        parts.append(type(current).__name__ + said)
        current = None if said else current.__cause__
    return " from ".join(parts)


def detail(exc: BaseException) -> str:
    """What may follow the type of ``exc``: ``: <message>`` of an ``OwnMessage``,
    `` (<codes>)``, or nothing."""
    if isinstance(exc, OwnMessage):
        return f": {exc}"
    found = list(_codes(exc))
    return f" ({', '.join(found)})" if found else ""


def _codes(exc: BaseException) -> Iterator[str]:
    if isinstance(exc, BaseExceptionGroup):
        yield "of " + " and ".join(sorted({type(e).__name__ for e in exc.exceptions}))
    yield from _database(exc)
    yield from _storage(exc)
    # Only Python's own OSErrors: the numbers of others (name resolution, TLS) mean something else.
    number = exc.errno if isinstance(exc, OSError) and type(exc).__module__ == "builtins" else None
    if number is not None and number in errno.errorcode:
        yield errno.errorcode[number]
    if type(exc).__module__.startswith("specivo_speech.") and _is_code(code := getattr(exc, "code", None)):
        yield str(code)
    if isinstance(exc, RuntimeError) and "out of memory" in str(exc).lower():  # torch, CTranslate2
        yield "out_of_memory"


def _is_code(value: object) -> bool:
    return isinstance(value, str) and _CODE.match(value) is not None


def _database(exc: BaseException) -> Iterator[str]:
    """The codes of a database driver's error, also inside SQLAlchemy's (``orig``). Read by
    attribute: ``core`` imports no database library."""
    driver = getattr(exc, "orig", None)
    if isinstance(driver, BaseException):
        yield type(driver).__name__
    else:
        driver = exc
    state, name = getattr(driver, "sqlstate", None), getattr(driver, "sqlite_errorname", None)
    if isinstance(state, str) and _SQLSTATE.match(state):
        yield f"SQLSTATE {state}"
    elif _is_code(name):
        yield str(name)
    elif type(driver).__module__.startswith("psycopg"):
        text = str(driver).lower()
        yield from [word for phrase, word in _PHRASES if phrase in text][:1]
    elif type(exc).__module__.startswith("sqlalchemy.") and _is_code(code := getattr(exc, "code", None)):
        yield f"sqlalchemy {code}"  # the error's page: https://sqlalche.me/e/20/<code>


def _storage(exc: BaseException) -> Iterator[str]:
    """The S3 error code and HTTP status of botocore's ``ClientError`` (its message also names
    the operation and what the server said)."""
    response = getattr(exc, "response", None)
    if not type(exc).__module__.startswith("botocore") or not isinstance(response, dict):
        return
    if _is_code(code := (response.get("Error") or {}).get("Code")):
        yield str(code)
    if isinstance(status := (response.get("ResponseMetadata") or {}).get("HTTPStatusCode"), int):
        yield f"HTTP {status}"

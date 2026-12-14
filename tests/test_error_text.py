"""What a log line says about an exception (``core.error_text``), in messages and tracebacks."""

from __future__ import annotations

import errno
import logging
import sqlite3

import psycopg
import pytest
from botocore.exceptions import ClientError
from sqlalchemy.exc import IntegrityError, OperationalError

from specivo_speech.core import logs
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.errors import MediaRefused, ScratchFull

SECRET = "marker words"


def _caused(error: Exception, cause: Exception) -> Exception:
    error.__cause__ = cause
    return error


def _s3(code: str) -> ClientError:
    answer = {"Error": {"Code": code, "Message": SECRET}, "ResponseMetadata": {"HTTPStatusCode": 503}}
    return ClientError(answer, "PutObject")  # type: ignore[arg-type]


def _sqlite_error() -> sqlite3.Error:
    with pytest.raises(sqlite3.IntegrityError) as raised:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE t (n UNIQUE)")
        conn.executemany("INSERT INTO t VALUES (?)", [(SECRET,), (SECRET,)])
    return raised.value


def _sql(kind: type, driver: Exception) -> Exception:
    return kind(f"INSERT {SECRET}", {"v": SECRET}, driver)


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (RuntimeError(SECRET), "RuntimeError"),
        (OSError(errno.ENOSPC, SECRET, f"/tmp/{SECRET}"), "OSError (ENOSPC)"),
        (_s3("SlowDown"), "ClientError (SlowDown, HTTP 503)"),
        (_s3(SECRET), "ClientError (HTTP 503)"),  # a server's free text is no code
        (_caused(RuntimeError(SECRET), _s3("AccessDenied")), "RuntimeError from ClientError (AccessDenied, HTTP 503)"),
        (
            _sql(IntegrityError, psycopg.errors.UniqueViolation(SECRET)),
            "IntegrityError (UniqueViolation, SQLSTATE 23505)",
        ),
        (
            _sql(OperationalError, psycopg.OperationalError(f"connection to {SECRET} failed: Connection refused")),
            "OperationalError (OperationalError, connection_refused)",
        ),
        (
            _sql(OperationalError, psycopg.OperationalError(f'password authentication failed for "{SECRET}"')),
            "OperationalError (OperationalError, auth_failed)",
        ),
        *(
            (_sql(OperationalError, psycopg.OperationalError(text)), f"OperationalError (OperationalError, {word})")
            for text, word in [
                (f'root certificate file "/{SECRET}" does not exist', "tls"),
                ("SSL error: certificate verify failed", "tls"),
                (f'FATAL: database "{SECRET}" does not exist', "no_such_database_or_role"),
                ("fe_sendauth: no password supplied", "no_password"),
                (
                    f'[::1]: Connection refused; 127.0.0.1: FATAL: database "{SECRET}" does not exist',
                    "no_such_database_or_role",
                ),
                (f'FATAL: permission denied for database "{SECRET}"', "no_connect_right"),
                (
                    f'connection to server on socket "/{SECRET}/.s.PGSQL.5432" failed: No such file or directory',
                    "no_such_socket",
                ),
            ]
        ),
        (
            _sql(OperationalError, psycopg.OperationalError("Verbindung abgelehnt")),
            "OperationalError (OperationalError)",
        ),
        (_sql(IntegrityError, _sqlite_error()), "IntegrityError (IntegrityError, SQLITE_CONSTRAINT_UNIQUE)"),
        (RuntimeError(f"CUDA out of memory {SECRET}"), "RuntimeError (out_of_memory)"),
        (ExceptionGroup(SECRET, [ValueError(SECRET), KeyError(SECRET)]), "ExceptionGroup (of KeyError and ValueError)"),
        (ScratchFull("scratch has 1 bytes free"), "ScratchFull: scratch has 1 bytes free"),
        (MediaRefused("too_many_streams", "40"), "MediaRefused: too_many_streams: 40"),
    ],
)
def test_the_type_and_a_code_never_the_message(error: Exception, said: str) -> None:
    assert safe_error(error) == said
    assert SECRET not in logs.stack_without_messages(error)


def test_our_formatter_leaves_a_cached_traceback_alone() -> None:
    try:
        raise RuntimeError(SECRET)
    except RuntimeError as exc:
        record = logging.LogRecord("x", logging.ERROR, "", 0, "failed", None, (type(exc), exc, exc.__traceback__))
    assert SECRET in logging.Formatter().format(record)  # which keeps its traceback on the record
    ours = logs.MessagelessFormatter("%(message)s").format(record)
    assert SECRET not in ours and "builtins.RuntimeError" in ours

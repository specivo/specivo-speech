"""Daemon database connections: autocommit by default, short explicit transactions.

The daemon does long work (model loads, ffmpeg, transcription) between statements. A
psycopg2 connection outside autocommit opens a transaction on any statement, even a
SELECT, and keeps it open until the next commit; a server with
``idle_in_transaction_session_timeout`` then kills the session mid-file. So every
daemon connection runs in autocommit, and the few places that need several statements
to be atomic use ``transaction()``.
"""

from __future__ import annotations

from contextlib import contextmanager

import psycopg2

# Errors after which the connection cannot be used again.
CONNECTION_ERRORS = (psycopg2.OperationalError, psycopg2.InterfaceError)


def connect(conn_factory):
    """A new connection from ``conn_factory``, switched to autocommit."""
    conn = conn_factory()
    conn.autocommit = True
    return conn


def is_lost(conn, exc: BaseException | None = None) -> bool:
    """True when ``conn`` is closed or ``exc`` is an error that leaves it unusable."""
    return conn is None or bool(conn.closed) or isinstance(exc, CONNECTION_ERRORS)


def close_quietly(conn) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


@contextmanager
def transaction(conn):
    """Run the block as one transaction: commit at the end, roll back on error.

    On an autocommit connection autocommit is switched off for the block and back on
    afterwards. On a connection already outside autocommit (tests, older callers) it
    simply commits or rolls back. Keep the block short: no slow work inside.
    """
    was_autocommit = conn.autocommit
    if was_autocommit:
        conn.autocommit = False
    try:
        yield conn
        conn.commit()
    except BaseException:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        if was_autocommit and not conn.closed:
            conn.autocommit = True

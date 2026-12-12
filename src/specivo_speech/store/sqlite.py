"""SQLite as the database of the single-user local profile: what differs from PostgreSQL.

One file, one process (``specivo-speech local``), several threads. Everything the engines
and the migration runner do differently on SQLite is here; the expressions that differ are
in ``store.types``, the in-process wake-up in ``store.notify``.

- **Connections.** Write-ahead logging (a reader never waits for the writer),
  ``synchronous=NORMAL``, foreign keys on, and a wait of ``BUSY_TIMEOUT_SECS`` for the write
  lock. SQLite older than 3.35 is refused (``RETURNING``).
- **Transactions.** The driver starts none of its own; every ``begin()`` and ``abegin()``
  is ``BEGIN IMMEDIATE``, so a transaction that reads first and writes later holds the
  write lock from its start. A deferred one would fail at its first write whenever another
  connection wrote in between (``SQLITE_BUSY_SNAPSHOT``, which no wait resolves). The
  price: transactions run one after the other, which is why they must stay short (one over
  ``SLOW_TRANSACTION_SECS`` is logged at DEBUG). Autocommit reads (``aread()``) take no lock.
  The wait is the same on both engines: a wait blocks no event loop (the async driver has a
  thread per connection), and a shorter one would only turn a late answer into an error.
- **Row locks.** ``FOR UPDATE`` and ``SKIP LOCKED`` compile to nothing: the write lock
  already keeps every other transaction out.
- **Schema.** A new file starts from ``alembic/sqlite_0011.sql``, the schema of revision
  ``0011_remote_engines`` frozen as SQLite DDL, and every later revision runs on it as on
  PostgreSQL. It cannot go below that revision. Migrations run with foreign keys off (a
  batch operation rebuilds a table by dropping the old one); ``PRAGMA foreign_key_check``
  must find nothing before the transaction commits.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import URL, Connection, Engine, event

from specivo_speech.store import notify

log = logging.getLogger("store.sqlite")

DIALECT = "sqlite"
BEGIN = "BEGIN IMMEDIATE"
ASYNC_DRIVER = "sqlite+aiosqlite"

MIN_VERSION = (3, 35, 0)
BUSY_TIMEOUT_SECS = 10
SLOW_TRANSACTION_SECS = 0.2

# The revision a new database starts at, and its schema.
FIRST_REVISION = "0011_remote_engines"
SNAPSHOT = Path(__file__).parent / "alembic" / "sqlite_0011.sql"

_PRAGMAS = (
    f"PRAGMA busy_timeout={BUSY_TIMEOUT_SECS * 1000}",  # first: the next one may wait for a lock
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA foreign_keys=ON",
)
_STARTED = "specivo_speech_begun_at"


class SQLiteError(RuntimeError):
    """This SQLite library, or this database file, cannot be used."""


def is_sqlite(url: URL) -> bool:
    return url.get_backend_name() == DIALECT


def connect_args() -> dict[str, Any]:
    return {"timeout": BUSY_TIMEOUT_SECS}


def check_version(version: tuple[int, ...] = sqlite3.sqlite_version_info) -> None:
    """Refuse a library without ``RETURNING`` (added in SQLite 3.35)."""
    if version < MIN_VERSION:
        needed, found = (".".join(map(str, v)) for v in (MIN_VERSION, version))
        raise SQLiteError(f"SQLite {found} is too old: the local profile needs {needed} or newer")


def is_locked(exc: BaseException) -> bool:
    """Another transaction kept the write lock longer than ``BUSY_TIMEOUT_SECS``."""
    code = getattr(getattr(exc, "orig", None), "sqlite_errorcode", None)
    return code is not None and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def install(engine: Engine) -> None:
    """The connection settings and the transaction form above, on ``engine``."""
    check_version()
    event.listen(engine, "connect", _on_connect)
    event.listen(engine, "begin", _on_begin)
    event.listen(engine, "commit", _on_commit)
    event.listen(engine, "rollback", _on_rollback)
    event.listen(engine, "invalidate", _on_invalidate)


def _on_connect(dbapi_connection: Any, record: Any) -> None:
    dbapi_connection.isolation_level = None  # the driver issues no BEGIN of its own
    cursor = dbapi_connection.cursor()
    try:
        for pragma in _PRAGMAS:
            cursor.execute(pragma)
    finally:
        cursor.close()


def _on_begin(conn: Connection) -> None:
    if conn.get_execution_options().get("isolation_level") == "AUTOCOMMIT":
        return
    conn.exec_driver_sql(BEGIN)
    conn.info[_STARTED] = time.monotonic()


def _on_commit(conn: Connection) -> None:
    """Just before the commit. A worker woken here sees the job all the same: its claim
    begins a transaction, which waits for this one's write lock."""
    notify.WAKEUPS.deliver(conn)
    _log_if_slow(conn)


def _on_rollback(conn: Connection) -> None:
    if conn.invalidated:  # given up by ``_on_invalidate``; it has no ``info`` to look at
        return
    notify.WAKEUPS.forget(conn)
    _log_if_slow(conn)


def _on_invalidate(dbapi_connection: Any, record: Any, exception: BaseException | None) -> None:
    """A call was cancelled inside a statement (a client that went away, a deadline), so the
    connection is thrown away. Closing it is not enough to end its transaction: a cursor
    somebody still refers to keeps it open, and with it the write lock."""
    if dbapi_connection is None:
        return
    try:
        dbapi_connection.rollback()
    except Exception as exc:
        log.warning("Could not roll back a cancelled transaction: %s", type(exc).__name__)


def _log_if_slow(conn: Connection) -> None:
    started = conn.info.pop(_STARTED, None)
    if started is None:
        return
    secs = time.monotonic() - started
    if secs > SLOW_TRANSACTION_SECS:
        log.debug("A transaction held the write lock for %.0f ms", secs * 1000)


# -- migrations ---------------------------------------------------------------------------


@contextmanager
def migration(conn: Connection) -> Generator[None]:
    """One transaction for a whole upgrade or downgrade, with foreign keys off; it commits
    only when every reference holds. A second process waits for the write lock."""
    _set_foreign_keys(conn, False)  # no effect inside a transaction, so before it
    try:
        with conn.begin():
            yield
            broken = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
            if broken:
                tables = ", ".join(sorted({str(row[0]) for row in broken}))
                raise SQLiteError(f"the migration would leave broken references in: {tables}; nothing was changed")
    finally:
        _set_foreign_keys(conn, True)


def _set_foreign_keys(conn: Connection, on: bool) -> None:
    cursor = conn.connection.cursor()  # the driver's: SQLAlchemy would begin a transaction
    try:
        cursor.execute(f"PRAGMA foreign_keys={'ON' if on else 'OFF'}")
    finally:
        cursor.close()


def create_first_schema(conn: Connection) -> None:
    """The tables of ``FIRST_REVISION`` in an empty database (the caller stamps it)."""
    for statement in snapshot_statements():
        conn.exec_driver_sql(statement)


def snapshot_statements() -> list[str]:
    """The snapshot's statements: each ends with ``;`` at the end of a line."""
    lines = [line for line in SNAPSHOT.read_text().splitlines() if not line.startswith("--")]
    parts = "\n".join(lines).split(";\n")
    return [part.strip().removesuffix(";") for part in parts if part.strip()]

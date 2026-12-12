"""Checks of the local profile's SQLite file: the library, the settings every connection
must have, and whether the file is whole."""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import Connection, text

from specivo_speech.doctor import Result, failed, passed


def _pragma(conn: Connection, name: str) -> str:
    return str(conn.execute(text(f"PRAGMA {name}")).scalar())


def version(conn: Connection) -> Result:
    """``store.sqlite`` refuses a library that is too old, so a connection shows it is not."""
    return passed("sqlite_version", f"SQLite {conn.execute(text('SELECT sqlite_version()')).scalar_one()}")


def journal(conn: Connection) -> Result:
    name = "sqlite_journal"
    mode = _pragma(conn, "journal_mode")
    if mode != "wal":
        return failed(name, f"journal_mode is {mode}, not wal: keep the data directory on a local disk")
    return passed(name, "write-ahead log")


def foreign_keys(conn: Connection) -> Result:
    name = "sqlite_foreign_keys"
    if _pragma(conn, "foreign_keys") != "1":
        return failed(name, "foreign keys are not enforced: this SQLite library was built without them")
    broken = conn.execute(text("PRAGMA foreign_key_check")).fetchall()
    if broken:
        return failed(name, f"{len(broken)} broken references in: {', '.join(sorted({str(r[0]) for r in broken}))}")
    return passed(name, "enforced, no broken reference")


def integrity(conn: Connection) -> Result:
    name = "sqlite_integrity"
    found = _pragma(conn, "quick_check")
    if found != "ok":
        return failed(name, "the database file is damaged: restore a backup")
    return passed(name, "quick_check found no damage")


CHECKS: tuple[Callable[[Connection], Result], ...] = (version, journal, foreign_keys, integrity)


def checks(conn: Connection) -> list[Result]:
    return [check(conn) for check in CHECKS]

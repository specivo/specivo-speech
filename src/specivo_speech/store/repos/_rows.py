"""Small helpers shared by the repositories."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Connection, Executable

from specivo_speech.store.rows import from_row


def one_or_none[T](conn: Connection, stmt: Executable, cls: type[T]) -> T | None:
    row = conn.execute(stmt).mappings().first()
    return None if row is None else from_row(cls, row)


def all_rows[T](conn: Connection, stmt: Executable, cls: type[T]) -> list[T]:
    return [from_row(cls, row) for row in conn.execute(stmt).mappings()]


def one[T](conn: Connection, stmt: Executable, cls: type[T]) -> T:
    row = conn.execute(stmt).mappings().one()
    return from_row(cls, row)


def changed(result: Any) -> bool:
    """True when a single-row UPDATE or DELETE matched its row."""
    return result.rowcount == 1

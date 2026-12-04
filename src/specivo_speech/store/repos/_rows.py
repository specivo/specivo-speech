"""Small helpers shared by the repositories."""

from __future__ import annotations

from typing import Any, Literal

from sqlalchemy import Connection, Executable, Select

from specivo_speech.store.rows import from_row


def one_or_none[T](conn: Connection, stmt: Executable, cls: type[T]) -> T | None:
    row = conn.execute(stmt).mappings().first()
    return None if row is None else from_row(cls, row)


def all_rows[T](conn: Connection, stmt: Executable, cls: type[T]) -> list[T]:
    return [from_row(cls, row) for row in conn.execute(stmt).mappings()]


def one[T](conn: Connection, stmt: Executable, cls: type[T]) -> T:
    row = conn.execute(stmt).mappings().one()
    return from_row(cls, row)


# A row lock for a read: FOR SHARE, FOR UPDATE, or none.
type RowLock = Literal["share", "update"] | None


def locked(stmt: Select, lock: RowLock) -> Select:
    if lock is None:
        return stmt
    return stmt.with_for_update(read=lock == "share")


def changed(result: Any) -> bool:
    """True when a single-row UPDATE or DELETE matched its row."""
    return result.rowcount == 1

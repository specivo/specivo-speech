"""Small helpers shared by the repositories."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from sqlalchemy import ColumnElement, Connection, Executable, Select, exists, literal_column

from specivo_speech.core.ids import id_time
from specivo_speech.store.rows import from_row
from specivo_speech.store.tables import jobs, tenants


def identity(row_id: uuid.UUID) -> dict[str, Any]:
    """The ``id`` and ``created_at`` of a new row: ``created_at`` is the time inside the
    UUID v7 id (millisecond precision), never the database clock, so the list filters
    ``created_after`` / ``created_before`` (which compare the id) agree with the
    ``created_at`` a client sees. It may be a millisecond or so ahead of the wall clock
    (``new_id`` borrows the next millisecond when its counter is full, and never goes
    back with the clock): keep it equal to the id's time, do not switch to ``now()``."""
    return {"id": row_id, "created_at": id_time(row_id)}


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


def upsert_insert(conn: Connection) -> Any:
    """The dialect's INSERT construct, which has ``on_conflict_do_update``."""
    if conn.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert
    return insert


def changed(result: Any) -> bool:
    """True when a single-row UPDATE or DELETE matched its row."""
    return result.rowcount == 1


def _tenant_is(tenant_id: ColumnElement[uuid.UUID], status: str) -> ColumnElement[bool]:
    found = exists().where(tenants.c.id == tenant_id, tenants.c.status == literal_column(f"'{status}'"))
    return found.correlate_except(tenants)


def tenant_active(tenant_id: ColumnElement[uuid.UUID]) -> ColumnElement[bool]:
    """The tenant in this column is active (a primary-key probe per row)."""
    return _tenant_is(tenant_id, "active")


def tenant_suspended(tenant_id: ColumnElement[uuid.UUID]) -> ColumnElement[bool]:
    """The tenant in this column is suspended."""
    return _tenant_is(tenant_id, "suspended")


def of_active_tenant() -> ColumnElement[bool]:
    """The job's tenant is active, as the claim requires."""
    return tenant_active(jobs.c.tenant_id)

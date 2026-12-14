"""Column types and SQL expressions that behave the same on PostgreSQL and SQLite.

- ``UTCDateTime``: timestamps are always timezone-aware UTC in Python. PostgreSQL stores
  ``timestamptz``; SQLite (the single-user local profile) stores a fixed-width ISO text
  ``YYYY-MM-DD HH:MM:SS.ffffff`` in UTC, so text comparison is time comparison. A naive
  datetime is refused when bound: it has no defined zone.
- ``utcnow()`` and ``utc_after(seconds)``: "now" in SQL, from the database's clock and
  in the storage format of ``UTCDateTime`` on each dialect. Leases and retry times are
  compared across hosts, so they never use a worker's clock. Every column that SQL
  compares against "now" defaults to ``utcnow()``.
- ``utc_moved(column, since)``: a stored time moved on by the time passed since another one.
- ``utc_trunc(unit, when)``: the start of the UTC ``day`` or ``month`` ``when`` is in.
- ``any_true(column)``: whether a boolean column is true in any row of the group.
- ``json_is_number(element)``: whether a JSON element is a number.
- ``JSONType``: ``jsonb`` on PostgreSQL, JSON text elsewhere. Lists (``scopes``,
  ``allowed_cidrs``) are JSON lists too.
- ``BigInt``: ``bigint`` on PostgreSQL, ``INTEGER`` on SQLite (64-bit there, and the
  rowid alias for an identity key).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Integer, String, literal_column
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.types import TypeDecorator, TypeEngine

JSONType = JSON().with_variant(JSONB(), "postgresql")
BigInt = BigInteger().with_variant(Integer(), "sqlite")

# Python format of the SQLite text form; strftime('%f') in SQLite gives SS.SSS, the
# expressions below append three zeros to reach the same width.
_SQLITE_FORMAT = "%Y-%m-%d %H:%M:%S.%f"


class UTCDateTime(TypeDecorator[datetime]):
    """A timezone-aware UTC datetime on every dialect."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(26))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> Any:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("naive datetime: pass a timezone-aware value")
        value = value.astimezone(UTC)
        if dialect.name == "sqlite":
            return value.strftime(_SQLITE_FORMAT)
        return value

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, str):
            return datetime.strptime(value, _SQLITE_FORMAT).replace(tzinfo=UTC)
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class utcnow(FunctionElement[datetime]):
    """The database's current time, as ``UTCDateTime`` stores it."""

    type = UTCDateTime()
    inherit_cache = True


class utc_wall_clock(FunctionElement[datetime]):
    """The database's time at this moment, also later in a transaction (``utcnow`` is the
    transaction's start on PostgreSQL)."""

    type = UTCDateTime()
    inherit_cache = True


class utc_after(FunctionElement[datetime]):
    """The database's current time plus a number of seconds (a bound value)."""

    type = UTCDateTime()
    inherit_cache = True


@compiles(utcnow, "postgresql")
def _utcnow_pg(element: utcnow, compiler: SQLCompiler, **kw: Any) -> str:
    return "now()"


@compiles(utcnow, "sqlite")
def _utcnow_sqlite(element: utcnow, compiler: SQLCompiler, **kw: Any) -> str:
    return "(strftime('%Y-%m-%d %H:%M:%f', 'now') || '000')"


@compiles(utcnow)
def _utcnow_default(element: utcnow, compiler: SQLCompiler, **kw: Any) -> str:
    return "CURRENT_TIMESTAMP"


@compiles(utc_wall_clock, "postgresql")
def _utc_wall_clock_pg(element: utc_wall_clock, compiler: SQLCompiler, **kw: Any) -> str:
    return "clock_timestamp()"


@compiles(utc_wall_clock)
def _utc_wall_clock_default(element: utc_wall_clock, compiler: SQLCompiler, **kw: Any) -> str:
    return compiler.process(utcnow(), **kw)


@compiles(utc_after, "postgresql")
def _utc_after_pg(element: utc_after, compiler: SQLCompiler, **kw: Any) -> str:
    seconds = compiler.process(list(element.clauses)[0], **kw)
    return f"(now() + make_interval(secs => {seconds}))"


@compiles(utc_after, "sqlite")
def _utc_after_sqlite(element: utc_after, compiler: SQLCompiler, **kw: Any) -> str:
    seconds = compiler.process(list(element.clauses)[0], **kw)
    return f"(strftime('%Y-%m-%d %H:%M:%f', 'now', ({seconds}) || ' seconds') || '000')"


class utc_moved(FunctionElement[datetime]):
    """``column + (now - since)``: both stored times (``UTCDateTime``)."""

    type = UTCDateTime()
    inherit_cache = True


@compiles(utc_moved, "postgresql")
def _utc_moved_pg(element: utc_moved, compiler: SQLCompiler, **kw: Any) -> str:
    column, since = (compiler.process(clause, **kw) for clause in element.clauses)
    return f"({column} + (now() - {since}))"


@compiles(utc_moved, "sqlite")
def _utc_moved_sqlite(element: utc_moved, compiler: SQLCompiler, **kw: Any) -> str:
    column, since = (compiler.process(clause, **kw) for clause in element.clauses)
    passed = f"((julianday('now') - julianday({since})) * 86400.0)"
    return f"(strftime('%Y-%m-%d %H:%M:%f', {column}, {passed} || ' seconds') || '000')"


class _utc_trunc(FunctionElement[datetime]):
    type = UTCDateTime()
    inherit_cache = True


def utc_trunc(unit: Literal["day", "month"], when: Any) -> _utc_trunc:
    """The start of the UTC day or month ``when`` is in. The unit is a literal, not a bound
    value, so a SELECT and a GROUP BY hold the same expression for PostgreSQL."""
    if unit not in _SQLITE_PERIODS:
        raise ValueError(f"not a period: {unit!r}")
    return _utc_trunc(literal_column(f"'{unit}'"), when)


# The period's start in the text form of ``UTCDateTime``.
_SQLITE_PERIODS = {"day": "%Y-%m-%d 00:00:00.000000", "month": "%Y-%m-01 00:00:00.000000"}


@compiles(_utc_trunc, "postgresql")
def _utc_trunc_pg(element: _utc_trunc, compiler: SQLCompiler, **kw: Any) -> str:
    unit, when = (compiler.process(clause, **kw) for clause in element.clauses)
    return f"date_trunc({unit}, {when}, 'UTC')"


@compiles(_utc_trunc, "sqlite")
def _utc_trunc_sqlite(element: _utc_trunc, compiler: SQLCompiler, **kw: Any) -> str:
    unit, when = (compiler.process(clause, **kw) for clause in element.clauses)
    return f"strftime('{_SQLITE_PERIODS[unit.strip("'")]}', {when})"


class any_true(FunctionElement[bool]):
    """An aggregate: true when the boolean is true in any row (NULL rows do not count)."""

    type = Boolean()
    inherit_cache = True


@compiles(any_true, "postgresql")
def _any_true_pg(element: any_true, compiler: SQLCompiler, **kw: Any) -> str:
    return f"bool_or({compiler.process(element.clauses, **kw)})"


@compiles(any_true, "sqlite")
def _any_true_sqlite(element: any_true, compiler: SQLCompiler, **kw: Any) -> str:
    return f"max({compiler.process(element.clauses, **kw)})"


class json_is_number(FunctionElement[bool]):
    """Whether a JSON element (``column["key"]``) is a number."""

    type = Boolean()
    inherit_cache = True


@compiles(json_is_number, "postgresql")
def _json_is_number_pg(element: json_is_number, compiler: SQLCompiler, **kw: Any) -> str:
    return f"(jsonb_typeof({compiler.process(element.clauses, **kw)}) = 'number')"


@compiles(json_is_number, "sqlite")
def _json_is_number_sqlite(element: json_is_number, compiler: SQLCompiler, **kw: Any) -> str:
    return f"(json_type({compiler.process(element.clauses, **kw)}) IN ('integer', 'real'))"


class db_role_default(FunctionElement[str]):
    """The connected role as a column default: ``CURRENT_USER``; SQLite has no roles."""

    type = String()
    inherit_cache = True


@compiles(db_role_default, "postgresql")
def _db_role_default_pg(element: db_role_default, compiler: SQLCompiler, **kw: Any) -> str:
    return "CURRENT_USER"


@compiles(db_role_default, "sqlite")
def _db_role_default_sqlite(element: db_role_default, compiler: SQLCompiler, **kw: Any) -> str:
    return "'local'"

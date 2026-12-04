"""Column types and SQL expressions that behave the same on PostgreSQL and SQLite.

- ``UTCDateTime``: timestamps are always timezone-aware UTC in Python. PostgreSQL stores
  ``timestamptz``; SQLite (the single-user profile, later) stores a fixed-width ISO text
  ``YYYY-MM-DD HH:MM:SS.ffffff`` in UTC, so text comparison is time comparison. A naive
  datetime is refused when bound: it has no defined zone.
- ``utcnow()`` and ``utc_after(seconds)``: "now" in SQL, from the database's clock and
  in the storage format of ``UTCDateTime`` on each dialect. Leases and retry times are
  compared across hosts, so they never use a worker's clock. Every column that SQL
  compares against "now" defaults to ``utcnow()``.
- ``JSONType``: ``jsonb`` on PostgreSQL, JSON text elsewhere. Lists (``scopes``,
  ``allowed_cidrs``) are JSON lists too.
- ``BigInt``: ``bigint`` on PostgreSQL, ``INTEGER`` on SQLite (64-bit there, and the
  rowid alias for an identity key).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, DateTime, Integer, String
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


@compiles(utc_after, "postgresql")
def _utc_after_pg(element: utc_after, compiler: SQLCompiler, **kw: Any) -> str:
    seconds = compiler.process(list(element.clauses)[0], **kw)
    return f"(now() + make_interval(secs => {seconds}))"


@compiles(utc_after, "sqlite")
def _utc_after_sqlite(element: utc_after, compiler: SQLCompiler, **kw: Any) -> str:
    seconds = compiler.process(list(element.clauses)[0], **kw)
    return f"(strftime('%Y-%m-%d %H:%M:%f', 'now', ({seconds}) || ' seconds') || '000')"

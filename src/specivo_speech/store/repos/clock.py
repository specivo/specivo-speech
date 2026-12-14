"""The database's clock, for code that compares a time it holds with a stored one.

Stored times that SQL compares against "now" come from the database's clock
(``store.types.utcnow()``); a process's own clock may differ from it (a database in a VM,
in another container or on another host). Code that must decide in Python whether such
a time has passed reads "now" here, inside its transaction, instead of using
``datetime.now``. On PostgreSQL it is the transaction's start, the same value every
``utcnow()`` and ``utc_after()`` of that transaction uses. On SQLite it is the time of the
statement, so two statements of one transaction may be a moment apart.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import Connection, select

from specivo_speech.store.scope import cross_tenant
from specivo_speech.store.types import utc_wall_clock, utcnow


@cross_tenant
def now(conn: Connection) -> datetime:
    """The database's current time (timezone-aware UTC)."""
    return conn.execute(select(utcnow())).scalar_one()


@cross_tenant
def wall(conn: Connection) -> datetime:
    """The database's time at this moment: for a transaction that waited for a lock and compares
    with a time written by the one it waited for, which ``now`` may be earlier than."""
    return conn.execute(select(utc_wall_clock())).scalar_one()


def _next_period_start(at: datetime, period: Literal["day", "month"]) -> datetime:
    """When the UTC day or month after the one ``at`` is in starts (calendar arithmetic in
    UTC, whatever the database session's time zone)."""
    day = at.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return day + timedelta(days=1)
    first = day.replace(day=1)
    return first.replace(year=first.year + 1, month=1) if first.month == 12 else first.replace(month=first.month + 1)


@cross_tenant
def next_period(conn: Connection, period: Literal["day", "month"]) -> datetime:
    """When the next UTC day or month starts, after the database's "now"."""
    return _next_period_start(now(conn), period)

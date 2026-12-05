"""The database's clock, for code that compares a time it holds with a stored one.

Stored times that SQL compares against "now" come from the database's clock
(``store.types.utcnow()``); a process's own clock may differ from it (a database in a VM,
in another container or on another host). Code that must decide in Python whether such
a time has passed reads "now" here, inside its transaction, instead of using
``datetime.now``. On PostgreSQL it is the transaction's start, the same value every
``utcnow()`` and ``utc_after()`` of that transaction uses.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from sqlalchemy import Connection, func, literal_column, select

from specivo_speech.store.scope import cross_tenant
from specivo_speech.store.types import UTCDateTime, utcnow


@cross_tenant
def now(conn: Connection) -> datetime:
    """The database's current time (timezone-aware UTC)."""
    return conn.execute(select(utcnow())).scalar_one()


_ONE = {"day": "interval '1 day'", "month": "interval '1 month'"}


@cross_tenant
def next_period(conn: Connection, period: Literal["day", "month"]) -> datetime:
    """When the next UTC day or month starts, on the database's clock (PostgreSQL)."""
    later = utcnow() + literal_column(_ONE[period])
    return conn.execute(select(func.date_trunc(period, later, "UTC", type_=UTCDateTime()))).scalar_one()

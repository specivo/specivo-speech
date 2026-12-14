"""Portable types: aware UTC datetimes, the database clock, JSON, on PostgreSQL and SQLite."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import Column, Engine, MetaData, Table, create_engine, insert, select
from sqlalchemy.exc import StatementError

from specivo_speech.store import guard
from specivo_speech.store.rows import JobRow, from_row
from specivo_speech.store.types import JSONType, UTCDateTime, utc_after, utcnow

# Also run on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = pytest.mark.both_dialects

BANGKOK = timezone(timedelta(hours=7))


def _table() -> Table:
    return Table(
        "type_probe",
        MetaData(),
        Column("id", JSONType),
        Column("at", UTCDateTime(), server_default=utcnow()),
        Column("later", UTCDateTime()),
    )


@pytest.fixture(params=["sqlite", "store"])
def engine(request, store_engines: Engine) -> Engine:
    return create_engine("sqlite://") if request.param == "sqlite" else store_engines


def _roundtrip(engine: Engine, **values):
    table = _table()
    with guard.unguarded(), engine.begin() as conn:
        table.create(conn)
        try:
            conn.execute(insert(table).values(**values))
            return conn.execute(select(table, utcnow().label("now"), utc_after(90).label("soon"))).mappings().one()
        finally:
            table.drop(conn)


def test_datetimes_come_back_aware_in_utc(engine: Engine) -> None:
    sent = datetime(2026, 8, 1, 11, 3, 4, 500, tzinfo=BANGKOK)
    row = _roundtrip(engine, id={"k": "v"}, later=sent)
    assert row["later"] == sent and row["later"].tzinfo == UTC
    assert row["id"] == {"k": "v"}


def test_the_database_clock(engine: Engine) -> None:
    row = _roundtrip(engine, id=None)
    now = datetime.now(UTC)
    for value in (row["at"], row["now"]):
        assert value.tzinfo == UTC and abs(value - now) < timedelta(seconds=5)
    assert timedelta(seconds=89) < row["soon"] - row["now"] < timedelta(seconds=91)


def test_sqlite_text_sorts_like_time() -> None:
    engine = create_engine("sqlite://")
    early, late = datetime(2026, 1, 1, 9, tzinfo=UTC), datetime(2026, 1, 1, 10, 0, 0, 1, tzinfo=UTC)
    table = _table()
    with engine.begin() as conn:
        table.create(conn)
        conn.execute(insert(table), [{"later": late}, {"later": early}])
        assert conn.execute(select(table.c.later).order_by(table.c.later)).scalars().all() == [early, late]
        assert conn.execute(select(table.c.later).where(table.c.later > utcnow())).all() == []


def test_the_sqlite_clock_moves_within_a_transaction() -> None:
    """``store.repos.clock``: the time of the statement, not of the transaction."""
    with create_engine("sqlite://").begin() as conn:
        first = conn.execute(select(utcnow())).scalar_one()
        time.sleep(0.01)
        assert conn.execute(select(utcnow())).scalar_one() > first


def test_naive_datetimes_are_refused() -> None:
    engine = create_engine("sqlite://")
    table = _table()
    with engine.begin() as conn:
        table.create(conn)
        with pytest.raises(StatementError, match="naive"):
            conn.execute(insert(table).values(later=datetime(2026, 1, 1)))


def test_rows_normalise_driver_uuids() -> None:
    class DriverUUID(uuid.UUID):
        pass

    raw = uuid.uuid4()
    values = {name: None for name in JobRow.__dataclass_fields__}
    values.update(id=DriverUUID(int=raw.int), tenant_id=str(raw))
    row = from_row(JobRow, values)
    assert type(row.id) is uuid.UUID and row.id == raw

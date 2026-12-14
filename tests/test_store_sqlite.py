"""The store on SQLite: connection settings, transactions, the frozen schema and migrations.

Needs no database server and runs whatever ``SPEECH_TEST_DB`` is: each test has a SQLite
file of its own.
"""

from __future__ import annotations

import asyncio
import errno
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, Engine, inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.pool import NullPool

from specivo_speech.core import settings_database
from specivo_speech.core.settings import DatabaseSettings
from specivo_speech.store import engine as store_engine
from specivo_speech.store import guard, migrate, sqlite
from specivo_speech.store.tables import metadata

FIRST = sqlite.FIRST_REVISION


@pytest.fixture
def _sqlite_accepted() -> Iterator[None]:
    before = settings_database._sqlite_accepted
    settings_database.accept_sqlite()
    yield
    settings_database.accept_sqlite(before)


@pytest.fixture
def settings(_sqlite_accepted: None, tmp_path: Path) -> DatabaseSettings:
    return DatabaseSettings(DATABASE_URL=f"sqlite:///{tmp_path / 'one file.db'}")


@pytest.fixture
def eng(settings: DatabaseSettings) -> Iterator[Engine]:
    engine = store_engine.make_sync_engine(settings, pool_size=8)
    with guard.unguarded():
        yield engine
    engine.dispose()


# -- the URL ------------------------------------------------------------------------------


def test_a_server_process_refuses_a_sqlite_url() -> None:
    before = settings_database._sqlite_accepted
    settings_database.accept_sqlite(False)
    try:
        with pytest.raises(ValueError, match="SQLite is only for the single-user local profile"):
            settings_database.parse_database_url("sqlite:////srv/speech.db")
    finally:
        settings_database.accept_sqlite(before)


@pytest.mark.parametrize("url", ["sqlite:///speech.db", "sqlite://", "sqlite:////a.db?mode=ro", "sqlite://host/a.db"])
def test_a_sqlite_url_is_an_absolute_file(_sqlite_accepted: None, url: str) -> None:
    with pytest.raises(ValueError, match="sqlite:////absolute/path"):
        settings_database.parse_database_url(url)


def test_a_sqlite_file_needs_no_password(settings: DatabaseSettings) -> None:
    settings.require_database_password()
    assert settings.database_url.password is None


# -- connections and transactions -----------------------------------------------------------


def test_the_connection_settings(eng: Engine) -> None:
    with eng.connect() as conn:
        found = {
            name: conn.exec_driver_sql(f"PRAGMA {name}").scalar_one()
            for name in ("journal_mode", "synchronous", "foreign_keys", "busy_timeout")
        }
    assert found == {"journal_mode": "wal", "synchronous": 1, "foreign_keys": 1, "busy_timeout": 10_000}


async def test_the_async_engine_has_the_same_settings(settings: DatabaseSettings) -> None:
    engine = store_engine.make_async_engine(settings, pool_size=2, max_overflow=1, pool_timeout=1)  # as the API's
    with guard.unguarded():
        async with engine.begin() as conn:
            assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar_one() == 1
            assert (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar_one() == "wal"
    await engine.dispose()


def test_an_old_library_is_refused() -> None:
    with pytest.raises(sqlite.SQLiteError, match=r"SQLite 3\.34\.1 is too old.* 3\.35\.0"):
        sqlite.check_version((3, 34, 1))


def test_a_transaction_that_reads_first_never_fails_at_its_write(eng: Engine) -> None:
    """Read-then-write from many threads: each transaction has the write lock from its
    start, so none loses an update or meets SQLITE_BUSY_SNAPSHOT."""
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE counter (n INTEGER NOT NULL)"))
        conn.execute(text("INSERT INTO counter VALUES (0)"))
    errors: list[BaseException] = []

    def count_up() -> None:
        try:
            for _ in range(25):
                with eng.begin() as conn:
                    n = conn.execute(text("SELECT n FROM counter")).scalar_one()
                    conn.execute(text("UPDATE counter SET n = :n"), {"n": n + 1})
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=count_up) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert errors == []
    with eng.connect() as conn:
        assert conn.execute(text("SELECT n FROM counter")).scalar_one() == 200


def test_an_autocommit_read_does_not_wait_for_a_writer(eng: Engine) -> None:
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE t (n INTEGER)"))
    with eng.begin() as writer:
        writer.execute(text("INSERT INTO t VALUES (1)"))
        with eng.connect() as conn:
            reader = conn.execution_options(isolation_level="AUTOCOMMIT")
            assert reader.execute(text("SELECT count(*) FROM t")).scalar_one() == 0


def test_a_lock_held_too_long_is_told_apart(settings: DatabaseSettings, eng: Engine) -> None:
    impatient = store_engine.make_sync_engine(settings, poolclass=NullPool)
    with eng.begin(), impatient.connect() as conn:
        raw = conn.connection.cursor()
        raw.execute("PRAGMA busy_timeout=1")
        raw.close()
        with pytest.raises(OperationalError) as locked:
            conn.execute(text("SELECT 1"))
    assert sqlite.is_locked(locked.value) and store_engine.db_unreachable(locked.value)
    assert store_engine.unreachable_reason(locked.value) == "Database locked by another transaction for over 10s"
    assert store_engine.unreachable_reason(ConnectionRefusedError(errno.ECONNREFUSED, "db.example")) == (
        "Database unreachable (ConnectionRefusedError (ECONNREFUSED))"
    )
    assert not sqlite.is_locked(ValueError())


def test_a_savepoint_rolls_back_alone(eng: Engine) -> None:
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE u (n INTEGER UNIQUE)"))
        conn.execute(text("INSERT INTO u VALUES (1)"))
        with pytest.raises(IntegrityError), conn.begin_nested():
            conn.execute(text("INSERT INTO u VALUES (1)"))
        conn.execute(text("INSERT INTO u VALUES (2)"))
    with eng.connect() as conn:
        assert conn.execute(text("SELECT n FROM u ORDER BY n")).scalars().all() == [1, 2]


# -- the schema -----------------------------------------------------------------------------


def _described(eng: Engine) -> dict[str, dict]:
    """What SQLite reports of every table: columns, keys, unique and check constraints, indexes."""
    with eng.connect() as conn:
        found = inspect(conn)
        described = {}
        for table in found.get_table_names():
            if table == "alembic_version":
                continue
            described[table] = {
                "columns": [(c["name"], str(c["type"]), c["nullable"], c["default"]) for c in found.get_columns(table)],
                "primary key": found.get_pk_constraint(table),
                "foreign keys": sorted(found.get_foreign_keys(table), key=lambda k: str(k["name"])),
                "unique": sorted(found.get_unique_constraints(table), key=lambda k: str(k["name"])),
                "checks": sorted(found.get_check_constraints(table), key=lambda k: str(k["name"])),
                "indexes": sorted(
                    conn.execute(
                        text(
                            "SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = :t AND sql IS NOT NULL"
                        ),
                        {"t": table},
                    ).scalars()
                ),
            }
        return described


def _fresh(tmp_path: Path, name: str) -> Engine:
    return store_engine.make_sync_engine(DatabaseSettings(DATABASE_URL=f"sqlite:///{tmp_path / name}"))


def test_the_snapshot_and_the_later_revisions_build_the_tables(eng: Engine, tmp_path: Path) -> None:
    migrate.run_migrations(eng)
    from_tables = _fresh(tmp_path, "tables.db")
    with from_tables.begin() as conn:
        metadata.create_all(conn)
    expected, actual = _described(from_tables), _described(eng)
    from_tables.dispose()
    assert actual.keys() == expected.keys() == set(metadata.tables)
    for table in expected:
        assert actual[table] == expected[table], table
    assert migrate.current_revision(eng) == migrate.head_revision()
    with eng.connect() as conn:
        assert compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), metadata) == []
        assert conn.execute(text("SELECT id, retention_days FROM audit_settings")).all() == [(1, 365)]
    migrate.run_migrations(eng)  # at the newest revision: nothing to do


def _insert_tenant(conn: Connection) -> None:
    conn.execute(text("INSERT INTO tenants (id, name, created_at) VALUES ('a', 'north', '2026-01-01 00:00:00.000000')"))


def test_every_later_revision_goes_down_and_up_with_rows(eng: Engine) -> None:
    migrate.run_migrations(eng)
    with eng.begin() as conn:
        _insert_tenant(conn)
    newest = _described(eng)
    migrate.move_to(FIRST, eng)
    assert migrate.current_revision(eng) == FIRST
    assert "service_leases" not in _described(eng)
    migrate.run_migrations(eng)
    assert _described(eng) == newest
    with eng.connect() as conn:
        assert conn.execute(text("SELECT name FROM tenants")).scalars().all() == ["north"]
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1


@pytest.mark.parametrize("revision", ["base", "0010_url_fetches"])
def test_no_revision_before_the_snapshot(eng: Engine, revision: str) -> None:
    migrate.run_migrations(eng)
    with pytest.raises(migrate.MigrationError, match=f"starts at {FIRST}"):
        migrate.move_to(revision, eng)
    assert migrate.current_revision(eng) == migrate.head_revision()


def test_a_migration_that_breaks_a_reference_changes_nothing(eng: Engine) -> None:
    migrate.run_migrations(eng)
    with pytest.raises(sqlite.SQLiteError, match="broken references in: api_keys"), eng.connect() as conn:
        with sqlite.migration(conn):
            conn.execute(
                text(
                    "INSERT INTO api_keys (id, tenant_id, name, prefix, key_hash, scopes, created_at) "
                    "VALUES ('k', 'nobody', 'n', 'p', :hash, '[]', '2026-01-01 00:00:00.000000')"
                ),
                {"hash": "0" * 64},
            )
    with eng.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM api_keys")).scalar_one() == 0
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1


# -- a call that is cancelled ----------------------------------------------------------------

# Runs long enough to be cut off while the database works.
_SLOW = text(
    "INSERT INTO notes WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3000000) "
    "SELECT max(i) FROM n"
)


@pytest.mark.parametrize("pooled", [True, False])
async def test_a_transaction_cancelled_in_a_statement_lets_the_write_lock_go(
    eng: Engine, settings: DatabaseSettings, pooled: bool
) -> None:
    """A client that went away, or a request's deadline: the next writer must not wait for it."""
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE notes (n INTEGER)"))
    options = {"pool_size": 1, "max_overflow": 0} if pooled else {"poolclass": NullPool}
    engine = store_engine.make_async_engine(settings, **options)

    async def write() -> None:
        async with engine.begin() as conn:
            await conn.execute(_SLOW)

    for _ in range(3):
        task = asyncio.create_task(write())
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    started = time.monotonic()
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO notes VALUES (1)"))
    with eng.begin() as conn:
        assert conn.execute(text("SELECT n FROM notes")).scalars().all() == [1]
    assert time.monotonic() - started < 5
    await engine.dispose()


async def test_a_transaction_cancelled_while_it_waits_for_the_lock_never_takes_it(
    eng: Engine, settings: DatabaseSettings
) -> None:
    engine = store_engine.make_async_engine(settings, pool_size=1, max_overflow=0)

    async def wait_for_the_lock() -> None:
        async with engine.begin():
            raise AssertionError("the lock was free")

    with eng.begin() as holder:
        holder.execute(text("CREATE TABLE notes (n INTEGER)"))
        task = asyncio.create_task(wait_for_the_lock())
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.sleep(0.1)
    with pytest.raises(asyncio.CancelledError):
        await task
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO notes VALUES (1)"))
    await engine.dispose()


def test_an_invalidated_connection_of_the_sync_engine_lets_the_write_lock_go(eng: Engine) -> None:
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE notes (n INTEGER)"))
        conn.execute(text("INSERT INTO notes VALUES (1), (2)"))
    with eng.connect() as conn:
        transaction = conn.begin()
        unread = conn.connection.cursor()  # a reference that outlives the connection
        unread.execute("INSERT INTO notes VALUES (3) RETURNING n")
        conn.invalidate()
        transaction.rollback()
    with eng.begin() as conn:
        conn.execute(text("INSERT INTO notes VALUES (4)"))
        assert conn.execute(text("SELECT n FROM notes")).scalars().all() == [1, 2, 4]
    del unread

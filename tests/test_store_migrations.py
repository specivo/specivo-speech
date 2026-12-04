"""Alembic migrations: round trip, the start-up rules, and equality with ``store/tables.py``.

The catalog test builds the schema twice, once with ``metadata.create_all`` and once by
the migrations, each in its own PostgreSQL schema, and compares what PostgreSQL itself
reports: constraint and index definitions, storage options, column types, defaults and
nullability. Alembic's own comparison runs as well; the catalog test is the strict one.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, event, inspect, text
from sqlalchemy.pool import NullPool

from specivo_speech.store import guard, migrate
from specivo_speech.store.engine import make_sync_engine
from specivo_speech.store.tables import metadata
from tests.conftest import database_settings, reset_schema

CATALOG = {
    "constraints": """
        SELECT cl.relname, con.conname, pg_get_constraintdef(con.oid)
        FROM pg_constraint con JOIN pg_class cl ON cl.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = cl.relnamespace
        WHERE n.nspname = :schema AND cl.relname <> 'alembic_version'
        ORDER BY 1, 2
    """,
    "indexes": """
        SELECT tablename, indexname, replace(indexdef, :schema || '.', '')
        FROM pg_indexes WHERE schemaname = :schema AND tablename <> 'alembic_version'
        ORDER BY 1, 2
    """,
    "storage": """
        SELECT cl.relname, cl.reloptions FROM pg_class cl
        JOIN pg_namespace n ON n.oid = cl.relnamespace
        WHERE n.nspname = :schema AND cl.relkind = 'r' AND cl.relname <> 'alembic_version'
        ORDER BY 1
    """,
    "columns": """
        SELECT table_name, column_name, ordinal_position, data_type, is_nullable, column_default,
               is_identity, identity_generation
        FROM information_schema.columns
        WHERE table_schema = :schema AND table_name <> 'alembic_version'
        ORDER BY 1, 3
    """,
}


def _engine_in(schema: str) -> Engine:
    eng = make_sync_engine(database_settings(), poolclass=NullPool)

    @event.listens_for(eng, "connect")
    def _search_path(dbapi_conn, _record) -> None:
        with dbapi_conn.cursor() as cur:
            cur.execute(f"SET search_path TO {schema}")
        dbapi_conn.commit()

    return eng


@pytest.fixture
def two_schemas(store_engines: Engine) -> Iterator[tuple[Engine, Engine]]:
    names = ("cmp_tables", "cmp_migrations")
    with guard.unguarded(), store_engines.begin() as conn:
        for name in names:
            conn.execute(text(f"DROP SCHEMA IF EXISTS {name} CASCADE"))
            conn.execute(text(f"CREATE SCHEMA {name}"))
    engines = tuple(_engine_in(n) for n in names)
    try:
        yield engines  # ty: ignore[invalid-yield]
    finally:
        for eng in engines:
            eng.dispose()
        with guard.unguarded(), store_engines.begin() as conn:
            for name in names:
                conn.execute(text(f"DROP SCHEMA IF EXISTS {name} CASCADE"))


def _catalog(eng: Engine, schema: str) -> dict[str, list[tuple]]:
    with guard.unguarded(), eng.connect() as conn:
        return {k: [tuple(r) for r in conn.execute(text(q), {"schema": schema})] for k, q in CATALOG.items()}


def test_create_all_and_the_migrations_build_the_same_catalog(two_schemas: tuple[Engine, Engine]) -> None:
    from_tables, from_migrations = two_schemas
    with guard.unguarded(), from_tables.begin() as conn:
        metadata.create_all(conn)
    migrate.run_migrations(from_migrations)
    expected, actual = _catalog(from_tables, "cmp_tables"), _catalog(from_migrations, "cmp_migrations")
    for part in CATALOG:
        assert actual[part] == expected[part], part
    storage = ["fillfactor=85", "autovacuum_vacuum_scale_factor=0.02", "autovacuum_vacuum_threshold=1000"]
    assert ("jobs", storage) in actual["storage"]


def test_alembic_finds_no_difference(store_engines: Engine) -> None:
    with guard.unguarded(), store_engines.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), metadata)
    assert diff == []


def test_downgrade_to_base_and_back(store_engines: Engine) -> None:
    try:
        migrate.downgrade(store_engines, "base")
        with guard.unguarded(), store_engines.connect() as conn:
            assert set(inspect(conn).get_table_names()) <= {"alembic_version"}
        assert migrate.current_revision(store_engines) is None
        migrate.move_to("0001_baseline", store_engines)
        assert migrate.current_revision(store_engines) == migrate.head_revision() == "0001_baseline"
    finally:
        reset_schema(store_engines)


def test_without_migrate_on_start_an_old_schema_refuses_to_start(store_engines: Engine) -> None:
    try:
        migrate.downgrade(store_engines, "base")
        with pytest.raises(migrate.MigrationError, match="needs 0001_baseline"):
            migrate.prepare_schema(False, store_engines)
        migrate.prepare_schema(True, store_engines)
        migrate.prepare_schema(False, store_engines)
    finally:
        reset_schema(store_engines)


def _advisory_waiters(conn) -> int:
    return conn.execute(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")).scalar_one()


def test_concurrent_migrations_wait_for_each_other(store_engines: Engine) -> None:
    """Three processes starting at once: the advisory lock serialises them, all succeed.

    The test holds the lock itself until all three wait on it, so they really start
    together. Separate processes, as in a deployment (Alembic's ``context`` is per
    process).
    """
    import os
    import subprocess
    import sys
    import time

    lock_engine = make_sync_engine(database_settings(), poolclass=NullPool)
    procs: list[subprocess.Popen] = []
    try:
        migrate.downgrade(store_engines, "base")
        with guard.unguarded(), lock_engine.connect() as holder:
            holder.execute(text("SELECT pg_advisory_lock(:k)"), {"k": migrate.MIGRATION_LOCK_KEY})
            holder.commit()
            code = "from specivo_speech.store.migrate import run_migrations; run_migrations()"
            procs = [
                subprocess.Popen([sys.executable, "-c", code], env=os.environ.copy(), stderr=subprocess.PIPE, text=True)
                for _ in range(3)
            ]
            deadline = time.monotonic() + 60
            with guard.unguarded(), lock_engine.connect() as watcher:
                while _advisory_waiters(watcher) < 3:
                    assert time.monotonic() < deadline, "the migrating processes never waited on the lock"
                    assert all(p.poll() is None for p in procs), "a process ended before taking the lock"
                    time.sleep(0.1)
                    watcher.rollback()
            holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": migrate.MIGRATION_LOCK_KEY})
            holder.commit()
        results = [(p.returncode, err) for p in procs for _, err in [p.communicate(timeout=120)]]
        assert [rc for rc, _ in results] == [0, 0, 0], results
        assert migrate.current_revision(store_engines) == "0001_baseline"
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
        lock_engine.dispose()
        reset_schema(store_engines)


def test_a_role_without_ddl_rights_starts_when_migrations_are_off(store_engines: Engine) -> None:
    """MIGRATE_ON_START=false only reads alembic_version: data rights are enough."""
    from sqlalchemy.exc import ProgrammingError

    role, password = "speech_dml_only", "dml-only-test-password"
    admin_sql = [
        f"DROP ROLE IF EXISTS {role}",
        f"CREATE ROLE {role} LOGIN PASSWORD '{password}'",
        f"GRANT USAGE ON SCHEMA public TO {role}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}",
    ]
    with guard.unguarded(), store_engines.begin() as conn:
        for sql in admin_sql:
            conn.execute(text(sql))
    from specivo_speech.core.settings import DatabaseSettings
    from tests.conftest import TEST_PG_HOST, TEST_PG_PORT

    settings = DatabaseSettings(
        ENVIRONMENT="development",
        POSTGRES_HOST=TEST_PG_HOST,
        POSTGRES_PORT=TEST_PG_PORT,
        POSTGRES_USER=role,
        POSTGRES_PASSWORD=password,
        POSTGRES_DB="transcribe",
    )
    limited = make_sync_engine(settings, poolclass=NullPool)
    try:
        migrate.prepare_schema(False, limited)
        with guard.unguarded(), limited.begin() as conn, pytest.raises(ProgrammingError):
            conn.execute(text("CREATE TABLE ddl_probe (x int)"))
    finally:
        limited.dispose()
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(text(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}"))
            conn.execute(text(f"REVOKE ALL ON SCHEMA public FROM {role}"))
            conn.execute(text(f"DROP ROLE {role}"))


def test_the_migration_command(store_engines: Engine, capsys, monkeypatch) -> None:
    from specivo_speech.cli.migrate import main

    monkeypatch.setattr(migrate, "_engine", lambda engine: (store_engines, False))
    assert main(["--status"]) == 0
    assert "head:    0001_baseline" in capsys.readouterr().out
    assert main(["--to", "nope"]) == 1
    assert main([]) == 0
    assert "Schema at 0001_baseline" in capsys.readouterr().out

"""Alembic migrations: round trip, the start-up rules, and equality with ``store/tables.py``.

The catalog test builds the schema twice, once with ``metadata.create_all`` and once by
the migrations, each in its own PostgreSQL schema, and compares what PostgreSQL itself
reports: constraint and index definitions, storage options, column types, defaults and
nullability. Alembic's own comparison runs as well; the catalog test is the strict one.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator

import psycopg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Engine, event, insert, inspect, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from specivo_speech.store import guard, migrate
from specivo_speech.store.engine import make_sync_engine
from specivo_speech.store.tables import metadata
from tests.conftest import database_settings, make_direct_engine, reset_schema

# Also run through PgBouncer (make test-pgbouncer).
pytestmark = pytest.mark.pgbouncer

# The newest revision.
HEAD = "0016_webhook_follow_ups"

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


@pytest.mark.both_dialects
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
        migrate.move_to(HEAD, store_engines)
        assert migrate.current_revision(store_engines) == migrate.head_revision() == HEAD
    finally:
        reset_schema(store_engines)


def test_without_migrate_on_start_an_old_schema_refuses_to_start(store_engines: Engine) -> None:
    try:
        migrate.downgrade(store_engines, "base")
        with pytest.raises(migrate.MigrationError, match=f"needs {HEAD}"):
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

    # The test's own session lock on the database itself: behind a transaction pooler the
    # migrating processes go through the pooler, the holder never does.
    lock_engine = make_direct_engine()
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
        assert migrate.current_revision(store_engines) == HEAD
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
    settings = database_settings(role, password)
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


@pytest.mark.both_dialects
def test_the_migration_command(store_engines: Engine, capsys, monkeypatch) -> None:
    from specivo_speech.cli.migrate import main
    from specivo_speech.store import engine as store_engine

    monkeypatch.setattr(migrate, "_engine", lambda engine, migration=True: (store_engines, False))
    # The command switches the process to the migration engine: the test's, restored after.
    monkeypatch.setattr(store_engine, "make_migration_engine", lambda settings=None: store_engines)
    monkeypatch.setattr(store_engine, "_sync", store_engine._sync)
    assert main(["--status"]) == 0
    assert f"head:    {HEAD}" in capsys.readouterr().out
    assert main(["--to", "nope"]) == 1
    assert main([]) == 0
    assert f"Schema at {HEAD}" in capsys.readouterr().out


def _tables(eng: Engine) -> set[str]:
    with guard.unguarded(), eng.connect() as conn:
        return set(inspect(conn).get_table_names())


def test_the_webhooks_revision_upgrades_and_downgrades_with_data(store_engines: Engine) -> None:
    """0002 on a 0.1.0 database with rows: added without touching them; the downgrade drops
    only the webhook tables, and the upgrade runs again."""
    from specivo_speech.core.ids import new_id

    try:
        migrate.downgrade(store_engines, "0001_baseline")
        assert migrate.current_revision(store_engines) == "0001_baseline"
        assert not {"webhook_endpoints", "webhook_deliveries"} & _tables(store_engines)
        tenant_id, event_id = new_id(), new_id()
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(
                text("INSERT INTO tenants (id, name, created_at) VALUES (:id, 'north', now())"), {"id": tenant_id}
            )
            conn.execute(
                text(
                    "INSERT INTO outbox_events (id, tenant_id, type, payload, created_at) "
                    "VALUES (:id, :t, 'job.succeeded', '{}', now())"
                ),
                {"id": event_id, "t": tenant_id},
            )
        migrate.move_to(HEAD, store_engines)
        assert {"webhook_endpoints", "webhook_deliveries"} <= _tables(store_engines)
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO webhook_endpoints (id, tenant_id, url, events, secret, created_at) "
                    "VALUES (:id, :t, 'https://example.com/h', '[\"job.succeeded\"]', 'v1.k.s', now())"
                ),
                {"id": new_id(), "t": tenant_id},
            )
            pending = conn.execute(text("SELECT count(*) FROM outbox_events WHERE dispatched_at IS NULL")).scalar()
        assert pending == 1  # an event of 0.1.0 is fanned out after the upgrade
        migrate.downgrade(store_engines, "0001_baseline")
        assert not {"webhook_endpoints", "webhook_deliveries"} & _tables(store_engines)
        with guard.unguarded(), store_engines.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM outbox_events")).scalar() == 1
        migrate.move_to(HEAD, store_engines)
        assert migrate.current_revision(store_engines) == HEAD
    finally:
        reset_schema(store_engines)


def test_the_deletion_receipts_revision_upgrades_and_downgrades_with_data(store_engines: Engine) -> None:
    """0003 on a 0.2.0-pre database with files: added without touching them; a receipt
    refers to its tenant; the downgrade drops only the receipts, and the upgrade runs again."""
    from specivo_speech.core.ids import new_id

    try:
        migrate.downgrade(store_engines, "0002_webhooks")
        assert "deletion_receipts" not in _tables(store_engines)
        tenant_id = new_id()
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(
                text("INSERT INTO tenants (id, name, created_at) VALUES (:id, 'north', now())"), {"id": tenant_id}
            )
            for status in ("ready", "deleted"):
                conn.execute(
                    text(
                        "INSERT INTO files (id, tenant_id, status, role, blob_key, filename, client_ref, metadata, "
                        "sha256, deleted_at, created_at, updated_at) VALUES (:id, :t, :s, 'source', 'k', 'call.wav', "
                        "'ref-1', '{\"a\": 1}', :h, CASE WHEN :s = 'deleted' THEN now() END, now(), now())"
                    ),
                    {"id": new_id(), "t": tenant_id, "s": status, "h": "0" * 64},
                )
        migrate.move_to("0003_deletion_receipts", store_engines)
        assert "deletion_receipts" in _tables(store_engines)
        with guard.unguarded(), store_engines.connect() as conn:
            found = conn.execute(
                text("SELECT status, filename, client_ref, metadata, sha256 FROM files ORDER BY status")
            ).all()
        assert [tuple(r) for r in found] == [
            ("deleted", None, None, None, None),
            ("ready", "call.wav", "ref-1", {"a": 1}, "0" * 64),
        ]
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO deletion_receipts (id, tenant_id, cause, file_ids, blobs, blobs_removed, created_at) "
                    "VALUES (:id, :t, 'api', '[]', 2, 1, now())"
                ),
                {"id": new_id(), "t": tenant_id},
            )
        for bad in ("'purge', '[]', 0, 0", "'api', '[]', 1, 2", "'api', '[]', -1, 0"):
            with pytest.raises(Exception), guard.unguarded(), store_engines.begin() as conn:  # noqa: B017, PT011
                conn.execute(
                    text(
                        "INSERT INTO deletion_receipts (id, tenant_id, cause, file_ids, blobs, blobs_removed, "
                        f"created_at) VALUES (:id, :t, {bad}, now())"
                    ),
                    {"id": new_id(), "t": tenant_id},
                )
        migrate.downgrade(store_engines, "0002_webhooks")
        assert "deletion_receipts" not in _tables(store_engines)
        with guard.unguarded(), store_engines.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM tenants")).scalar() == 1
        migrate.move_to(HEAD, store_engines)
        assert migrate.current_revision(store_engines) == HEAD
    finally:
        reset_schema(store_engines)


def test_the_retention_revision_upgrades_and_downgrades_with_data(store_engines: Engine) -> None:
    """0004 on a database of 0003 with a file, a finished job, a transcript and a receipt:
    nothing is backfilled (null: kept until deleted), the receipt gets empty lists; the
    downgrade drops what 0003 cannot hold (receipts of the new causes, transcript
    tombstones) and keeps the rest; the upgrade runs again."""
    from specivo_speech.core.ids import new_id

    ids = {name: new_id() for name in ("tenant", "file", "job", "transcript", "gone", "receipt", "new_receipt")}
    try:
        migrate.downgrade(store_engines, "0003_deletion_receipts")
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(text("INSERT INTO tenants (id, name, created_at) VALUES (:tenant, 'north', now())"), ids)
            conn.execute(
                text(
                    "INSERT INTO files (id, tenant_id, status, role, blob_key, created_at, updated_at) "
                    "VALUES (:file, :tenant, 'ready', 'source', 'k', now(), now())"
                ),
                ids,
            )
            conn.execute(
                text(
                    "INSERT INTO jobs (id, tenant_id, type, status, pool, request, input_file_id, created_at, "
                    "updated_at, started_at, finished_at) VALUES (:job, :tenant, 'transcription', 'succeeded', "
                    "'inference', '{}', :file, now(), now(), now(), now())"
                ),
                ids,
            )
            for transcript in ("transcript", "gone"):
                conn.execute(
                    text(
                        "INSERT INTO transcripts (id, tenant_id, job_id, blob_key, bytes, sha256, json_bytes, "
                        "format_version, created_at) VALUES (:id, :tenant, :job, :key, 1, :h, 1, 1, now())"
                    ),
                    {**ids, "id": ids[transcript], "key": f"t-{transcript}", "h": "0" * 64},
                )
            conn.execute(
                text(
                    "INSERT INTO deletion_receipts (id, tenant_id, cause, file_ids, created_at) "
                    "VALUES (:receipt, :tenant, 'api', '[]', now())"
                ),
                ids,
            )
        migrate.move_to(HEAD, store_engines)
        with guard.unguarded(), store_engines.begin() as conn:
            file = conn.execute(text("SELECT expires_at, keep_after_use_secs FROM files")).one()
            job = conn.execute(text("SELECT expires_at, retain_secs FROM jobs")).one()
            transcript = conn.execute(
                text("SELECT expires_at, deleted_at FROM transcripts WHERE id = :transcript"), ids
            ).one()
            receipt = conn.execute(text("SELECT transcript_ids, job_ids, counts FROM deletion_receipts")).one()
            assert tuple(file) == (None, None) and tuple(job) == (None, None) and tuple(transcript) == (None, None)
            assert tuple(receipt) == ([], [], None)
            conn.execute(text("UPDATE transcripts SET deleted_at = now(), deleted_by = 'expiry' WHERE id = :gone"), ids)
            conn.execute(
                text(
                    "INSERT INTO deletion_receipts (id, tenant_id, cause, file_ids, transcript_ids, created_at) "
                    "VALUES (:new_receipt, :tenant, 'expiry', '[]', '[]', now())"
                ),
                ids,
            )
        for bad in ("deleted_by = 'expiry'", "deleted_at = now()", "deleted_at = now(), deleted_by = 'other'"):
            with pytest.raises(Exception), guard.unguarded(), store_engines.begin() as conn:  # noqa: B017, PT011
                conn.execute(text(f"UPDATE transcripts SET {bad} WHERE id = :transcript"), ids)
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(text("UPDATE tenants SET status = 'deleting' WHERE id = :tenant"), ids)
        with pytest.raises(RuntimeError, match="being purged"):  # the older code has no purge
            migrate.downgrade(store_engines, "0003_deletion_receipts")
        assert migrate.current_revision(store_engines) == HEAD
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(text("UPDATE tenants SET status = 'active' WHERE id = :tenant"), ids)
        migrate.downgrade(store_engines, "0003_deletion_receipts")
        with guard.unguarded(), store_engines.connect() as conn:
            assert [r[0] for r in conn.execute(text("SELECT id FROM transcripts"))] == [ids["transcript"]]
            assert [r[0] for r in conn.execute(text("SELECT id FROM deletion_receipts"))] == [ids["receipt"]]
            assert conn.execute(text("SELECT count(*) FROM jobs")).scalar() == 1
        migrate.move_to(HEAD, store_engines)
        assert migrate.current_revision(store_engines) == HEAD
    finally:
        reset_schema(store_engines)


def test_the_quotas_revision_upgrades_and_downgrades_with_data(store_engines: Engine) -> None:
    """0005 on a database of 0004 with a queued job: its audio length stays unknown (null);
    the downgrade drops the column and keeps the job; the upgrade runs again."""
    from specivo_speech.core.ids import new_id

    ids = {"tenant": new_id(), "job": new_id()}
    try:
        migrate.downgrade(store_engines, "0004_retention")
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(text("INSERT INTO tenants (id, name, created_at) VALUES (:tenant, 'north', now())"), ids)
            conn.execute(
                text(
                    "INSERT INTO jobs (id, tenant_id, type, status, pool, request, created_at, updated_at) "
                    "VALUES (:job, :tenant, 'transcription', 'queued', 'media', '{}', now(), now())"
                ),
                ids,
            )
        migrate.move_to(HEAD, store_engines)
        with guard.unguarded(), store_engines.begin() as conn:
            assert conn.execute(text("SELECT audio_ms FROM jobs")).scalar() is None
            conn.execute(text("UPDATE jobs SET audio_ms = 60000"))
        migrate.downgrade(store_engines, "0004_retention")
        with guard.unguarded(), store_engines.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM jobs")).scalar() == 1
        migrate.move_to(HEAD, store_engines)
        assert migrate.current_revision(store_engines) == HEAD
    finally:
        reset_schema(store_engines)


def test_the_webhook_routing_revision_upgrades_and_downgrades_with_data(store_engines: Engine) -> None:
    """0008 on a database of 0007 with an endpoint, a job and an event: none is the default,
    names an endpoint or is routed; the downgrade drops the columns and keeps the rows."""
    from specivo_speech.core.ids import new_id

    ids = {"tenant": new_id(), "job": new_id(), "endpoint": new_id(), "event": new_id()}
    try:
        migrate.downgrade(store_engines, "0007_audit_log")
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(text("INSERT INTO tenants (id, name, created_at) VALUES (:tenant, 'north', now())"), ids)
            conn.execute(
                text(
                    "INSERT INTO webhook_endpoints (id, tenant_id, url, events, secret, created_at) "
                    "VALUES (:endpoint, :tenant, 'https://example.com/h', '[\"job.succeeded\"]', 'v1.k.s', now())"
                ),
                ids,
            )
            conn.execute(
                text(
                    "INSERT INTO jobs (id, tenant_id, type, status, pool, request, created_at, updated_at) "
                    "VALUES (:job, :tenant, 'transcription', 'queued', 'media', '{}', now(), now())"
                ),
                ids,
            )
            conn.execute(
                text(
                    "INSERT INTO outbox_events (id, tenant_id, type, subject_id, payload, created_at) "
                    "VALUES (:event, :tenant, 'job.succeeded', :job, '{}', now())"
                ),
                ids,
            )
        migrate.move_to(HEAD, store_engines)
        with guard.unguarded(), store_engines.begin() as conn:
            assert conn.execute(text("SELECT is_default FROM webhook_endpoints")).scalar() is False
            assert conn.execute(text("SELECT webhook_endpoint_id FROM jobs")).scalar() is None
            assert conn.execute(text("SELECT endpoint_id FROM outbox_events")).scalar() is None
            conn.execute(text("UPDATE webhook_endpoints SET is_default = true"))
            conn.execute(text("UPDATE jobs SET webhook_endpoint_id = :endpoint"), ids)
            conn.execute(text("UPDATE outbox_events SET endpoint_id = :endpoint"), ids)
        migrate.downgrade(store_engines, "0007_audit_log")
        with guard.unguarded(), store_engines.connect() as conn:
            for table in ("webhook_endpoints", "jobs", "outbox_events"):
                assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar() == 1  # noqa: S608
        migrate.move_to(HEAD, store_engines)
        assert migrate.current_revision(store_engines) == HEAD
    finally:
        reset_schema(store_engines)


@pytest.mark.both_dialects
def test_the_parking_revision_upgrades_and_downgrades_with_data(store_engines: Engine) -> None:
    """0013 on a database of 0012 with queued jobs of a suspended and of an active tenant: only
    the first is parked, and its ``run_after`` stays; the downgrade drops the columns and the
    calls in flight and keeps the jobs; the upgrade parks again."""
    from specivo_speech.core.ids import new_id
    from specivo_speech.store.repos._rows import identity
    from specivo_speech.store.tables import jobs as jobs_table
    from specivo_speech.store.tables import recognize_calls
    from specivo_speech.store.tables import tenants as tenants_table
    from specivo_speech.store.types import utc_after

    ids = {"suspended": new_id(), "active": new_id()}
    columns = (jobs_table.c.tenant_id, jobs_table.c.run_after, jobs_table.c.parked_at, jobs_table.c.reserved_bytes)
    try:
        with guard.unguarded(), store_engines.begin() as conn:
            for status, tenant_id in ids.items():
                conn.execute(insert(tenants_table).values(**identity(tenant_id), name=status, status=status))
                conn.execute(
                    insert(jobs_table).values(
                        **identity(new_id()),
                        tenant_id=tenant_id,
                        type="conversion",
                        request={},
                        run_after=utc_after(600),
                        reserved_bytes=1000,
                    )
                )
            before = dict(conn.execute(select(jobs_table.c.tenant_id, jobs_table.c.run_after)).tuples().all())
            conn.execute(
                insert(recognize_calls).values(
                    id=new_id(), tenant_id=ids["active"], audio_ms=1, expires_at=utc_after(60)
                )
            )
        migrate.downgrade(store_engines, "0012_service_leases")
        assert "recognize_calls" not in _tables(store_engines)
        with store_engines.connect() as conn:
            names = {column["name"] for column in inspect(conn).get_columns("jobs")}
        assert not {"parked_at", "reserved_bytes"} & names
        migrate.move_to(HEAD, store_engines)
        with guard.unguarded(), store_engines.connect() as conn:
            rows = {row.tenant_id: row for row in conn.execute(select(*columns))}
        assert {tenant: row.run_after for tenant, row in rows.items()} == before
        assert rows[ids["suspended"]].parked_at is not None and rows[ids["active"]].parked_at is None
        with guard.unguarded(), store_engines.connect() as conn:
            suspended = conn.execute(select(tenants_table.c.updated_at).where(tenants_table.c.name == "suspended"))
            assert rows[ids["suspended"]].parked_at == suspended.scalar_one()  # since its suspension
        assert all(row.reserved_bytes is None for row in rows.values())
    finally:
        reset_schema(store_engines)


def test_the_wait_for_the_database_says_why(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def down(migrate_on_start: bool) -> None:
        raise OperationalError(
            "SELECT 1", {}, psycopg.OperationalError("connection to marker failed: Connection refused")
        )

    monkeypatch.setattr(migrate, "prepare_schema", down)
    caplog.set_level("INFO")
    why = "OperationalError (OperationalError, connection_refused)"
    with pytest.raises(migrate.MigrationError) as raised:
        migrate.wait_for_schema(True, threading.Event(), max_wait_secs=0.05)
    assert str(raised.value) == f"PostgreSQL not ready after 0s: {why}"
    assert "Waiting for PostgreSQL" in caplog.text and why in caplog.text and "marker" not in caplog.text


@pytest.mark.both_dialects
def test_the_audit_hardening_revision_upgrades_and_downgrades_with_rows(store_engines: Engine) -> None:
    """0015 on a database of 0014 with audit rows: those of ``cli`` stay, and only a purged
    tenant's rows lose their address. The downgrade keeps the rows."""
    from specivo_speech.core.ids import new_id
    from specivo_speech.store.repos._rows import identity
    from specivo_speech.store.tables import audit_log
    from specivo_speech.store.tables import tenants as tenants_table

    ids = {"deleted": new_id(), "active": new_id()}
    read = select(audit_log.c.tenant_id, audit_log.c.actor_kind, audit_log.c.ip).order_by(audit_log.c.id)
    try:
        migrate.downgrade(store_engines, "0014_usage_sums_index")
        with guard.unguarded(), store_engines.begin() as conn:
            for status, tenant_id in ids.items():
                conn.execute(insert(tenants_table).values(**identity(tenant_id), name=status, status=status))
                for kind in ("cli", "key"):
                    row = {"tenant_id": tenant_id, "actor_kind": kind, "action": "key.created", "ip": "192.0.2.7"}
                    conn.execute(insert(audit_log).values(**row))
        migrate.run_migrations(store_engines)
        expected = [(ids["deleted"], "cli", None), (ids["deleted"], "key", None)]
        expected += [(ids["active"], "cli", "192.0.2.7"), (ids["active"], "key", "192.0.2.7")]
        with guard.unguarded(), store_engines.connect() as conn:
            assert [tuple(row) for row in conn.execute(read)] == expected
        migrate.downgrade(store_engines, "0014_usage_sums_index")
        with guard.unguarded(), store_engines.connect() as conn:
            assert [tuple(row) for row in conn.execute(read)] == expected
            if store_engines.dialect.name == "postgresql":
                left = "SELECT proname FROM pg_proc WHERE proname LIKE 'audit\\_%' ORDER BY 1"
                assert conn.execute(text(left)).scalars().all() == ["audit_log_expire"]
        migrate.run_migrations(store_engines)
    finally:
        reset_schema(store_engines)


@pytest.mark.both_dialects
def test_the_webhook_follow_ups_revision_upgrades_and_downgrades_with_data(store_engines: Engine) -> None:
    """0016 on a database of 0015 with a file: it gets expiry notices as before, and a new file
    without the field too; the downgrade drops the column and the buckets and keeps the files."""
    from specivo_speech.core.ids import new_id
    from specivo_speech.store.repos._rows import identity
    from specivo_speech.store.tables import files, webhook_send_buckets
    from specivo_speech.store.tables import tenants as tenants_table
    from specivo_speech.store.types import utcnow

    tenant_id, old, new = new_id(), new_id(), new_id()

    def add_file(file_id, **values: object) -> None:
        with guard.unguarded(), store_engines.begin() as conn:
            row = {"tenant_id": tenant_id, "status": "ready", "blob_key": f"k/{file_id}", **values}
            conn.execute(insert(files).values(**identity(file_id), **row))

    try:
        with guard.unguarded(), store_engines.begin() as conn:
            conn.execute(insert(tenants_table).values(**identity(tenant_id), name="north"))
        migrate.downgrade(store_engines, "0015_audit_hardening")
        assert "webhook_send_buckets" not in _tables(store_engines)
        add_file(old)
        migrate.move_to(HEAD, store_engines)
        add_file(new)
        with guard.unguarded(), store_engines.begin() as conn:
            assert dict(conn.execute(select(files.c.id, files.c.notify_before_expiry)).tuples().all()) == {
                old: True,
                new: True,
            }
            conn.execute(update(files).where(files.c.id == new).values(notify_before_expiry=False))
            conn.execute(insert(webhook_send_buckets).values(tenant_id=tenant_id, full_at=utcnow()))
        migrate.downgrade(store_engines, "0015_audit_hardening")
        with store_engines.connect() as conn:
            assert "notify_before_expiry" not in {c["name"] for c in inspect(conn).get_columns("files")}
        assert "webhook_send_buckets" not in _tables(store_engines)
        migrate.move_to(HEAD, store_engines)
        with guard.unguarded(), store_engines.connect() as conn:
            assert set(conn.execute(select(files.c.id, files.c.notify_before_expiry)).tuples()) == {
                (old, True),
                (new, True),
            }
            assert conn.execute(select(webhook_send_buckets)).first() is None
        assert migrate.current_revision(store_engines) == HEAD
    finally:
        reset_schema(store_engines)

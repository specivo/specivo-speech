"""Migration runner against real, throw-away Postgres databases."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg2
import pytest

from specivo_speech.store import migrate
from tests.conftest import TEST_PG_PARAMS

_ADMIN = {**TEST_PG_PARAMS, "dbname": "postgres"}


@pytest.fixture
def empty_db() -> Iterator[dict[str, Any]]:
    """Create an empty database for one test and drop it afterwards; yields its connect params."""
    name = f"migrate_test_{uuid.uuid4().hex[:10]}"
    admin = psycopg2.connect(**_ADMIN)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f'CREATE DATABASE "{name}"')
    try:
        yield {**TEST_PG_PARAMS, "dbname": name}
    finally:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


def _query(params: dict[str, Any], sql: str):
    conn = psycopg2.connect(**params)
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall()
    finally:
        conn.close()


def _columns(params: dict[str, Any], table: str) -> set[str]:
    return {
        r[0] for r in _query(params, f"SELECT column_name FROM information_schema.columns WHERE table_name = '{table}'")
    }


def test_discover_lists_shipped_migrations_in_order():
    versions = [m.version for m in migrate.discover()]
    assert versions == sorted(versions)
    assert versions[0] == "001"


def test_discover_rejects_bad_names(tmp_path: Path):
    (tmp_path / "init.sql").write_text("SELECT 1;")
    with pytest.raises(migrate.MigrationError, match="NNN_name.sql"):
        migrate.discover(tmp_path)


def test_discover_rejects_duplicate_versions(tmp_path: Path):
    (tmp_path / "001_a.sql").write_text("SELECT 1;")
    (tmp_path / "001_b.sql").write_text("SELECT 1;")
    with pytest.raises(migrate.MigrationError, match="duplicate"):
        migrate.discover(tmp_path)


def test_empty_database_reaches_current_schema(empty_db):
    applied = migrate.run_migrations(empty_db)

    assert applied == [m.version for m in migrate.discover()]
    assert {"model", "diarize_method"} <= _columns(empty_db, "files")
    assert not {"dual_lang", "summary", "title"} & _columns(empty_db, "files")
    assert not {"dual_lang", "post_action"} & _columns(empty_db, "queues")
    dropped = ("segments", "persons", "speaker_samples", "tag_definitions", "file_annotations")
    dropped += ("segment_annotations", "collections", "collection_files")
    for table in dropped:
        assert _query(empty_db, f"SELECT to_regclass('public.{table}') IS NULL") == [(True,)], table
    assert _query(empty_db, "SELECT count(*) FROM pg_type WHERE typname = 'post_action'") == [(0,)]
    assert {"claimed_by", "heartbeat_at", "next_attempt_at"} <= _columns(empty_db, "files")
    assert _query(empty_db, "SELECT to_regclass('public.api_keys') IS NOT NULL") == [(True,)]
    assert _query(empty_db, "SELECT value FROM settings WHERE key = 'default_model'") == [("whisper-large-v3",)]
    recorded = _query(empty_db, "SELECT version, checksum FROM schema_migrations ORDER BY version")
    assert recorded == [(m.version, m.checksum) for m in migrate.discover()]


def test_second_run_applies_nothing(empty_db):
    migrate.run_migrations(empty_db)
    assert migrate.run_migrations(empty_db) == []


def test_applies_files_in_version_order(empty_db, tmp_path: Path):
    # 002 depends on 001; discovery sorts by version, not by name or creation time.
    (tmp_path / "002_child.sql").write_text("CREATE TABLE child (parent_id int REFERENCES parent(id));")
    (tmp_path / "001_parent.sql").write_text("CREATE TABLE parent (id int PRIMARY KEY);")

    assert migrate.run_migrations(empty_db, tmp_path) == ["001", "002"]
    assert _query(empty_db, "SELECT version, name FROM schema_migrations ORDER BY applied_at, version") == [
        ("001", "parent"),
        ("002", "child"),
    ]


def test_new_file_after_applied_ones_is_applied_alone(empty_db, tmp_path: Path):
    (tmp_path / "001_first.sql").write_text("CREATE TABLE first_table (id int);")
    migrate.run_migrations(empty_db, tmp_path)
    (tmp_path / "002_second.sql").write_text("CREATE TABLE second_table (id int);")

    assert migrate.run_migrations(empty_db, tmp_path) == ["002"]


def test_failed_migration_rolls_back_and_is_not_recorded(empty_db, tmp_path: Path):
    (tmp_path / "001_ok.sql").write_text("CREATE TABLE ok_table (id int);")
    (tmp_path / "002_bad.sql").write_text("CREATE TABLE half_done (id int);\nSELECT * FROM no_such_table;")

    with pytest.raises(migrate.MigrationError, match="002_bad"):
        migrate.run_migrations(empty_db, tmp_path)

    assert _query(empty_db, "SELECT version FROM schema_migrations") == [("001",)]
    assert _query(empty_db, "SELECT to_regclass('public.half_done') IS NULL") == [(True,)]

    (tmp_path / "002_bad.sql").write_text("CREATE TABLE half_done (id int);")
    assert migrate.run_migrations(empty_db, tmp_path) == ["002"]


def test_status_on_empty_database_lists_everything_pending(empty_db):
    states = {s for _, _, s in migrate.status(empty_db)}
    assert states == {"pending"}


def test_migrate_on_start_flag(monkeypatch):
    monkeypatch.delenv("MIGRATE_ON_START", raising=False)
    assert migrate.migrate_on_start_enabled() is True
    monkeypatch.setenv("MIGRATE_ON_START", "false")
    assert migrate.migrate_on_start_enabled() is False


def test_changed_file_after_it_was_applied_warns_and_is_not_rerun(empty_db, tmp_path: Path, caplog):
    path = tmp_path / "001_first.sql"
    path.write_text("CREATE TABLE first_table (id int);")
    migrate.run_migrations(empty_db, tmp_path)
    recorded = _query(empty_db, "SELECT checksum FROM schema_migrations")
    path.write_text("CREATE TABLE first_table (id int);\n-- edited\n")
    caplog.set_level("WARNING", logger=migrate.log.name)

    assert migrate.run_migrations(empty_db, tmp_path) == []

    assert "001_first changed after it was applied" in caplog.text
    assert _query(empty_db, "SELECT checksum FROM schema_migrations") == recorded


def test_unchanged_files_do_not_warn(empty_db, caplog):
    migrate.run_migrations(empty_db)
    caplog.set_level("WARNING", logger=migrate.log.name)
    migrate.run_migrations(empty_db)
    assert "changed after it was applied" not in caplog.text


def test_status_after_migrating_lists_everything_applied(empty_db):
    migrate.run_migrations(empty_db)
    assert {s for _, _, s in migrate.status(empty_db)} == {"applied"}

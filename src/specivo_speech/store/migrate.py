"""Schema migration runner.

Applies the SQL files in ``store/migrations/`` (named ``NNN_name.sql``) in order,
each in its own transaction together with a row in ``schema_migrations``. Safe to
run from several processes at once (an advisory lock serialises them) and safe to
run on every start: applied versions are skipped. A file whose checksum differs
from the one recorded when it was applied is reported with a warning; an applied
migration is never edited, a change goes into a new file.

Usage::

    specivo-speech migrate            # apply pending migrations
    specivo-speech migrate --status   # list applied and pending versions

Connection settings come from ``POSTGRES_HOST``, ``POSTGRES_PORT``,
``POSTGRES_USER``, ``POSTGRES_PASSWORD`` and ``POSTGRES_DB``.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("migrate")

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_FILE_RE = re.compile(r"^(\d{3})_([a-z0-9_]+)\.sql$")

# Arbitrary constant shared by every process that runs migrations.
_LOCK_KEY = 7_211_934_001

_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    checksum    TEXT NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


# Where to connect: keyword arguments of ``psycopg2.connect`` (what the processes
# pass, see ``DatabaseSettings.psycopg_params``) or a libpq connection string.
ConnectTarget = Mapping[str, Any] | str


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    path: Path

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.path.read_bytes()).hexdigest()


def discover(migrations_dir: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Return the migrations in ``migrations_dir`` sorted by version."""
    found: dict[str, Migration] = {}
    for path in sorted(migrations_dir.glob("*.sql")):
        m = _FILE_RE.match(path.name)
        if not m:
            raise MigrationError(f"migration file name must be NNN_name.sql: {path.name}")
        version, name = m.group(1), m.group(2)
        if version in found:
            raise MigrationError(f"duplicate migration version {version}: {found[version].path.name}, {path.name}")
        found[version] = Migration(version, name, path)
    return [found[v] for v in sorted(found)]


def connect_params_from_env() -> dict[str, Any]:
    """``psycopg2.connect`` arguments from POSTGRES_* (core.settings.DatabaseSettings)."""
    from specivo_speech.core.settings import load_database_settings

    return load_database_settings().psycopg_params()


def _connect(target: ConnectTarget | None):
    import psycopg2  # server extra; imported here so `migrate --help` needs no driver

    target = connect_params_from_env() if target is None else target
    if isinstance(target, str):
        return psycopg2.connect(target)
    return psycopg2.connect(**target)


def _applied(cur) -> dict[str, str]:
    cur.execute("SELECT version, checksum FROM schema_migrations")
    return {row[0]: row[1] for row in cur.fetchall()}


def run_migrations(target: ConnectTarget | None = None, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations. Returns the versions applied in this call.

    ``target`` defaults to the POSTGRES_* settings.
    """
    migrations = discover(migrations_dir)
    conn = _connect(target)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))
        conn.commit()
        try:
            return _run_locked(conn, migrations)
        finally:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))
            conn.commit()
    finally:
        conn.close()


def _run_locked(conn, migrations: list[Migration]) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(_CREATE_TABLE)
        applied = _applied(cur)
    conn.commit()

    for mig in migrations:
        if mig.version in applied and applied[mig.version] != mig.checksum:
            log.warning("Migration %s_%s changed after it was applied (checksum differs)", mig.version, mig.name)

    done: list[str] = []
    for mig in migrations:
        if mig.version in applied:
            continue
        log.info("Applying migration %s_%s", mig.version, mig.name)
        try:
            with conn.cursor() as cur:
                cur.execute(mig.sql)
                cur.execute(
                    "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                    (mig.version, mig.name, mig.checksum),
                )
            conn.commit()
        except Exception as exc:
            conn.rollback()
            raise MigrationError(f"migration {mig.version}_{mig.name} failed: {exc}") from exc
        done.append(mig.version)
    return done


def status(target: ConnectTarget | None = None, migrations_dir: Path = MIGRATIONS_DIR) -> list[tuple[str, str, str]]:
    """Return (version, name, state) per migration; state is applied or pending."""
    migrations = discover(migrations_dir)
    conn = _connect(target)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.schema_migrations') IS NOT NULL")
            applied: set[str] = set()
            if cur.fetchone()[0]:
                cur.execute("SELECT version FROM schema_migrations")
                applied = {row[0] for row in cur.fetchall()}
    finally:
        conn.close()
    return [(m.version, m.name, "applied" if m.version in applied else "pending") for m in migrations]


def migrate_on_start_enabled() -> bool:
    from specivo_speech.core.settings import load_daemon_settings

    return load_daemon_settings().migrate_on_start


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="specivo-speech migrate", description="Apply database schema migrations.")
    parser.add_argument("--status", action="store_true", help="list migrations and their state")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    from specivo_speech.core.settings import load_database_settings

    load_database_settings().require_database_password()
    try:
        if args.status:
            for version, name, state in status():
                print(f"{version}  {state:8}  {name}")
            return 0
        applied = run_migrations()
    except MigrationError as exc:
        log.error("%s", exc)
        return 1
    print("Applied: " + ", ".join(applied) if applied else "Schema is up to date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

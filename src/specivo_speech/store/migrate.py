"""Schema migrations with Alembic: the runner, the start-up check and the command.

The revisions live in ``store/alembic/versions/`` inside the package; the configuration
is built here, so no ``alembic.ini`` is needed. ``0001_baseline`` is the schema of 0.1.0;
every later change is a revision of its own (``0002_webhooks`` in 0.2.0), never an edit of
an applied one.

The command ``specivo-speech migrate`` is in ``cli/migrate.py``. Migrations and grants run
over ``MIGRATION_DATABASE_URL`` when it is set (normally a direct connection that bypasses a
pooler), else over ``DATABASE_URL``. Both locks they take are transaction-scoped
(``pg_advisory_xact_lock``), so they hold through a transaction pooler as well.

Processes call ``prepare_schema()`` at start: with ``MIGRATE_ON_START`` (the default) it
migrates, serialised by an advisory lock (``store/alembic/env.py``), so several processes
may start at once; without it, it refuses to start unless the database is at the newest
revision (migration is then a release step). That check only reads ``alembic_version``,
so processes that do not migrate need no DDL rights: a multi-tenant deployment runs
``specivo-speech migrate`` with an owner role and the services with
``MIGRATE_ON_START=false`` and a role that has only data rights.

A SQLite database (the single-user local profile) starts at ``store.sqlite.FIRST_REVISION``
from a frozen schema, then takes every later revision like PostgreSQL does.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import Connection, Engine, text
from sqlalchemy.pool import NullPool

from specivo_speech.core.error_text import OwnMessage, safe_error
from specivo_speech.store import sqlite

log = logging.getLogger("migrate")

ALEMBIC_DIR = Path(__file__).parent / "alembic"

# The advisory lock every migrating process takes (``store/alembic/env.py``).
MIGRATION_LOCK_KEY = 7_211_934_001


class MigrationError(OwnMessage, RuntimeError):
    pass


def alembic_config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(ALEMBIC_DIR))
    return cfg


def _engine(engine: Engine | None, *, migration: bool = True) -> tuple[Engine, bool]:
    """The given engine, or a throw-away one from the settings (True: dispose it): on
    ``MIGRATION_DATABASE_URL`` (else ``DATABASE_URL``), or with ``migration=False`` on
    ``DATABASE_URL`` (a read that any role may do, through any pooler)."""
    if engine is not None:
        return engine, False
    from specivo_speech.store.engine import make_migration_engine, make_sync_engine

    if migration:
        return make_migration_engine(), True
    return make_sync_engine(poolclass=NullPool), True


def _run(engine: Engine | None, fn, *args: str) -> None:
    eng, own = _engine(engine)
    try:
        with eng.connect() as conn:
            cfg = alembic_config()
            cfg.attributes["connection"] = conn
            if conn.dialect.name == sqlite.DIALECT:
                _run_on_sqlite(conn, cfg, fn, *args)
            else:
                fn(cfg, *args)
                conn.commit()
    finally:
        if own:
            eng.dispose()


def _run_on_sqlite(conn: Connection, cfg: Config, fn, revision: str) -> None:
    """The same in one transaction that checks the references; an empty database first gets
    the frozen schema. Refuses a target below it."""
    script = ScriptDirectory.from_config(cfg)
    if revision == "base" or _is_before(script, revision, sqlite.FIRST_REVISION):
        raise MigrationError(
            f"a SQLite database starts at {sqlite.FIRST_REVISION}: it cannot be at an earlier revision"
        )
    with sqlite.migration(conn):
        context = MigrationContext.configure(conn)
        current = context.get_current_revision()
        if current is not None and current not in {r.revision for r in script.walk_revisions()}:
            raise MigrationError(
                f"the database is at revision {current}, which this version does not know: a newer version made "
                "it. Use that version, or restore a backup made before the upgrade"
            )
        if current is None:
            sqlite.create_first_schema(conn)
            context.stamp(script, sqlite.FIRST_REVISION)
        fn(cfg, revision)


def _is_before(script: ScriptDirectory, revision: str, other: str) -> bool:
    """Whether ``revision`` is an ancestor of ``other``."""
    return revision != other and revision in {r.revision for r in script.iterate_revisions(other, "base")}


def run_migrations(engine: Engine | None = None, revision: str = "head") -> None:
    """Upgrade to ``revision`` (default: the newest); at the newest, grant the process
    roles that exist their rights again (``refresh_grants``)."""
    _run(engine, command.upgrade, revision)
    if revision == "head":
        refresh_grants(engine)


def refresh_grants(engine: Engine | None = None) -> list[str]:
    """Grant every process role that exists (``store.roles``, ``DB_ROLE_PREFIX``) exactly
    its rights, so a table a migration added is covered; the roles granted. PostgreSQL
    only; nothing when no role exists."""
    from specivo_speech.core.settings_security import RoleSettings
    from specivo_speech.store import roles

    eng, own = _engine(engine)
    try:
        if eng.dialect.name != "postgresql":
            return []
        with eng.begin() as conn:
            if not owns_schema(conn):
                return []  # a data role (MIGRATE_ON_START at head): only the owner grants
            # The migrations' lock: processes starting together grant one after the other.
            conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
            report = roles.apply(conn, RoleSettings().db_role_prefix)
        if report.granted:
            log.info("Granted the process roles their rights: %s", ", ".join(report.granted))
        return report.granted
    finally:
        if own:
            eng.dispose()


def owns_schema(conn: Connection) -> bool:
    """Whether the connected role owns the tables (holds the owner's rights)."""
    owner = conn.execute(
        text(
            "SELECT pg_has_role(current_user, c.relowner, 'USAGE') FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relname = 'alembic_version'"
        )
    ).scalar_one_or_none()
    return bool(owner)


def downgrade(engine: Engine | None = None, revision: str = "base") -> None:
    _run(engine, command.downgrade, revision)


def head_revision() -> str | None:
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


def current_revision(engine: Engine | None = None, *, migration: bool = True) -> str | None:
    """The database's revision, read over the migration path (``migration=False``:
    ``DATABASE_URL``)."""
    eng, own = _engine(engine, migration=migration)
    try:
        with eng.connect() as conn:
            return MigrationContext.configure(conn).get_current_revision()
    finally:
        if own:
            eng.dispose()


def require_current_schema(engine: Engine | None = None) -> None:
    """Refuse to start when the database is not at the newest revision."""
    current, head = current_revision(engine, migration=False), head_revision()
    if current != head:
        raise MigrationError(
            f"the database schema is at {current or 'no revision'}, this version needs {head}; "
            "run `specivo-speech migrate` (or set MIGRATE_ON_START=true)"
        )


def prepare_schema(migrate_on_start: bool, engine: Engine | None = None) -> None:
    """At process start: migrate (over ``MIGRATION_DATABASE_URL`` when it is set), or check
    that the schema is current (over ``DATABASE_URL``)."""
    if migrate_on_start:
        _warn_migrating_through_a_transaction_pooler(engine)
        run_migrations(engine)
    else:
        require_current_schema(engine)


def _warn_migrating_through_a_transaction_pooler(engine: Engine | None) -> None:
    if engine is not None:
        return
    from specivo_speech.core.settings import load_database_settings

    settings = load_database_settings()
    if settings.database_pooler == "transaction" and not settings.has_migration_url:
        log.warning(
            "MIGRATE_ON_START=true with DATABASE_POOLER=transaction and no MIGRATION_DATABASE_URL: the "
            "migrations run through the pooler (long DDL may hit its query_timeout); set "
            "MIGRATION_DATABASE_URL to a direct connection"
        )


def move_to(revision: str, engine: Engine | None = None) -> None:
    """Upgrade or downgrade to ``revision`` ("base": an empty schema)."""
    current = current_revision(engine)
    script = ScriptDirectory.from_config(alembic_config())
    if revision != "base":
        try:
            script.get_revision(revision)
        except CommandError as exc:
            raise MigrationError(f"unknown revision {revision!r}") from exc
    # Downgrade when the target is the current revision or one of its ancestors.
    if revision == "base" or (current and (revision == current or _is_before(script, revision, current))):
        downgrade(engine, revision)
    else:
        run_migrations(engine, revision)


def wait_for_schema(migrate_on_start: bool, stop: threading.Event, max_wait_secs: float = 60) -> bool:
    """At a daemon's start: wait until PostgreSQL answers (backing off up to 10 s), then
    ``prepare_schema``. False when ``stop`` was set meanwhile (a signal during the start);
    ``MigrationError`` when the database is not ready within ``max_wait_secs``."""
    from sqlalchemy.exc import OperationalError

    deadline = time.monotonic() + max_wait_secs
    delay = 1.0
    while not stop.is_set():
        try:
            prepare_schema(migrate_on_start)
            return True
        except OperationalError as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MigrationError(f"PostgreSQL not ready after {max_wait_secs:.0f}s: {safe_error(exc)}") from exc
            log.info("Waiting for PostgreSQL (%.0fs left): %s", remaining, safe_error(exc))
            stop.wait(min(delay, remaining))
            delay = min(delay * 2, 10.0)
    return False

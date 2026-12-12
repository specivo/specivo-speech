"""Alembic environment: online migrations only, one transaction, an advisory lock.

The runner (``store.migrate``) passes an open connection in
``config.attributes["connection"]``. On PostgreSQL the whole upgrade runs in one
transaction that first takes ``pg_advisory_xact_lock``: a second process starting at
the same time waits, then finds the schema at head and does nothing. The lock goes with
the transaction, also when the process dies, so it works through a transaction pooler
as well. On SQLite the runner has opened the transaction itself (``store.sqlite``), and it
commits it.
"""

from __future__ import annotations

from alembic import context
from sqlalchemy import text

from specivo_speech.store.migrate import MIGRATION_LOCK_KEY
from specivo_speech.store.tables import metadata


def run_migrations_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is None:
        raise RuntimeError("run migrations through specivo_speech.store.migrate (it passes the connection)")
    context.configure(
        connection=connection,
        target_metadata=metadata,
        compare_type=True,
        render_as_batch=connection.dialect.name == "sqlite",
        transaction_per_migration=False,
    )
    with context.begin_transaction():
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
        context.run_migrations()


if context.is_offline_mode():
    raise RuntimeError("offline (SQL script) migrations are not supported")
run_migrations_online()

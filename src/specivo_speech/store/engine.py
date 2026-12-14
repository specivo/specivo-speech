"""Database engines and transactions, sync and async: psycopg 3 on PostgreSQL.

The daemon, the commands and the migrations use the synchronous engine (its pool:
``WORKER_DB_POOL_*``); the API and the realtime worker the asynchronous one. Both are made
lazily from ``DatabaseSettings`` (``DATABASE_URL``) on first use; a process may configure
them first (pool sizes, a test database). Migrations and grants use an engine without a
pool on ``MIGRATION_DATABASE_URL`` (``make_migration_engine``).

Nothing here depends on a session: no session ``SET``, no session advisory lock, no
temporary table, no held cursor, no server-side prepared statement. The same code works
directly and through PgBouncer in session or transaction mode. Only ``store.notify``
LISTENs, on a connection of its own, and not behind a transaction pooler.

The single-user local profile runs the same code on a SQLite file; what its connections and
transactions do differently is in ``store.sqlite``.

Transactions belong to the caller: ``begin()`` / ``abegin()`` open one, short, unit of
work. Repository functions never begin or commit. Nothing slow runs inside a
transaction (no model load, no ffmpeg, no inference, no file I/O): a connection goes
back to the pool when the block ends, so no transaction is ever left open across slow
work.

The async side calls the same synchronous repository functions through
``AsyncConnection.run_sync``::

    async with abegin() as conn:
        job = await conn.run_sync(jobs.get, tenant, job_id)
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from sqlalchemy import URL, Connection, Engine, create_engine, event, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool

from specivo_speech.core import settings as core_settings
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.secret_files import read_secret_file
from specivo_speech.core.settings import DatabaseSettings, load_database_settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store import sqlite
from specivo_speech.store.scope import transaction_tenant

APPLICATION_NAME = "specivo-speech"

# psycopg prepares a statement after its fifth run on a connection; a transaction
# pooler (PgBouncer in transaction mode) hands the next transaction another server
# connection, where that prepared statement does not exist. None turns preparing off,
# so the service works behind such a pooler as well as on a direct connection.
#
# Socket limits, so a lost server or network never blocks a worker for long (libpq
# options; no statement_timeout: a long statement is a bug to see, not to cut off):
# give up connecting after 10 s; TCP keepalives after 30 s idle, every 10 s, 3 misses;
# unacknowledged data fails the connection after 30 s.
CONNECT_ARGS: dict[str, Any] = {
    "application_name": APPLICATION_NAME,
    "prepare_threshold": None,
    "connect_timeout": 10,
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 30000,
}

_sync: Engine | None = None
_async: AsyncEngine | None = None
_hooks: list[Callable[[Engine], None]] = []


def _engine_options(url: URL, options: dict[str, Any]) -> dict[str, Any]:
    options.setdefault("pool_pre_ping", True)
    options.setdefault("connect_args", sqlite.connect_args() if sqlite.is_sqlite(url) else dict(CONNECT_ARGS))
    # Statement parameters (client references, metadata, file names) never reach an
    # exception message or a log line.
    options.setdefault("hide_parameters", True)
    return options


def _read_password_per_connection(engine: Engine, settings: DatabaseSettings) -> None:
    """With ``DATABASE_PASSWORD_FILE``, read the file for every new connection (a sidecar
    may rewrite it with a fresh token; pooled connections keep theirs)."""
    path = settings.database_password_file
    if path is None:
        return

    @event.listens_for(engine, "do_connect")
    def _password(dialect: Any, conn_rec: Any, cargs: Any, cparams: dict[str, Any]) -> None:
        cparams["password"] = read_secret_file(path, "DATABASE_PASSWORD_FILE")


def _finish(engine: Engine, settings: DatabaseSettings) -> None:
    if sqlite.is_sqlite(engine.url):
        sqlite.install(engine)
    else:
        _read_password_per_connection(engine, settings)
    for hook in _hooks:
        hook(engine)


def make_sync_engine(settings: DatabaseSettings | None = None, **options: Any) -> Engine:
    """A synchronous engine; ``options`` go to ``create_engine`` (pool sizes, poolclass)."""
    settings = settings or load_database_settings()
    url = settings.database_url
    engine = create_engine(url, **_engine_options(url, options))
    _finish(engine, settings)
    return engine


def make_migration_engine(settings: DatabaseSettings | None = None) -> Engine:
    """A synchronous engine without a pool on ``MIGRATION_DATABASE_URL`` (else
    ``DATABASE_URL``): migrations, grants and the owner's checks."""
    settings = settings or load_database_settings()
    url = settings.migration_url
    engine = create_engine(url, **_engine_options(url, {"poolclass": NullPool}))
    _finish(engine, settings)
    return engine


def make_async_engine(settings: DatabaseSettings | None = None, **options: Any) -> AsyncEngine:
    """An asynchronous engine on the same URL (psycopg's async mode; aiosqlite)."""
    settings = settings or load_database_settings()
    url = settings.database_url
    if sqlite.is_sqlite(url):
        url = url.set(drivername=sqlite.ASYNC_DRIVER)
        options.setdefault("poolclass", AsyncAdaptedQueuePool)  # the driver's default keeps no connection
    engine = create_async_engine(url, **_engine_options(url, options))
    _finish(engine.sync_engine, settings)
    return engine


def add_engine_hook(hook: Callable[[Engine], None]) -> None:
    """Apply ``hook`` to the configured engines and to every engine made from now on."""
    _hooks.append(hook)
    for engine in (_sync, _async.sync_engine if _async is not None else None):
        if engine is not None:
            hook(engine)


def configure(*, sync: Engine | None = None, async_: AsyncEngine | None = None) -> None:
    """Use these engines from now on (a process's own pool settings, tests)."""
    global _sync, _async
    if sync is not None:
        _sync = sync
    if async_ is not None:
        _async = async_


def sync_engine() -> Engine:
    global _sync
    if _sync is None:
        settings = load_database_settings()
        _sync = make_sync_engine(settings, **settings.worker_pool_options())
    return _sync


def async_engine() -> AsyncEngine:
    """The configured async engine, else one with the API's pool (``API_DB_POOL_*``); the
    realtime worker configures its own (``REALTIME_DB_POOL_*``)."""
    global _async
    if _async is None:
        _async = make_async_engine(**core_settings.get_settings().api_pool_options())
    return _async


def dispose_sync() -> None:
    global _sync
    if _sync is not None:
        _sync.dispose()
        _sync = None


async def dispose_async() -> None:
    global _async
    if _async is not None:
        await _async.dispose()
        _async = None


def _check_tenant(tenant: TenantContext | None) -> None:
    if tenant is not None and not isinstance(tenant, TenantContext):
        raise TypeError(f"tenant must be a TenantContext, not {type(tenant).__name__}")


@contextmanager
def begin(tenant: TenantContext | None = None) -> Generator[Connection]:
    """One short transaction on the sync engine: commit at the end, roll back on error.

    With ``tenant``, every ``@tenant_scoped`` call inside must be for that tenant
    (``store.scope``); later the multi-tenant hardening sets it per transaction for
    row-level security.
    """
    _check_tenant(tenant)
    with transaction_tenant(tenant), sync_engine().begin() as conn:
        yield conn


@asynccontextmanager
async def abegin(tenant: TenantContext | None = None) -> AsyncGenerator[AsyncConnection]:
    """One short transaction on the async engine: commit at the end, roll back on error."""
    _check_tenant(tenant)
    with transaction_tenant(tenant):
        async with async_engine().begin() as conn:
            yield conn


@asynccontextmanager
async def aread() -> AsyncGenerator[AsyncConnection]:
    """A pooled connection in autocommit, for one read that needs no transaction (the
    authentication lookup): it saves the BEGIN and COMMIT round trips (the pool's pre-ping
    on checkout stays). SQLAlchemy resets the isolation level when the connection goes back
    to the pool. Never write through it; a unit of work uses ``abegin``."""
    async with async_engine().connect() as conn:
        yield await conn.execution_options(isolation_level="AUTOCOMMIT")


def db_unreachable(exc: BaseException) -> bool:
    """A lost or refused connection (worth waiting for), not a failed statement."""
    return isinstance(exc, OperationalError) or commit_outcome_unknown(exc)


def lock_refused(exc: BaseException) -> bool:
    """A statement gave up waiting for a lock: ``lock_timeout`` on PostgreSQL, the busy
    timeout on SQLite. Its transaction did nothing."""
    return sqlite.is_locked(exc) or getattr(getattr(exc, "orig", None), "sqlstate", None) == "55P03"


def unreachable_reason(exc: BaseException) -> str:
    """What to log about a ``db_unreachable`` error: on SQLite the file is there, but another
    transaction keeps its write lock."""
    if sqlite.is_locked(exc):
        return f"Database locked by another transaction for over {sqlite.BUSY_TIMEOUT_SECS:g}s"
    return f"Database unreachable ({safe_error(exc)})"


def commit_outcome_unknown(exc: BaseException) -> bool:
    """True when the connection broke, so the transaction may have committed or not.

    The caller then keeps what the transaction's rows point to (a stored blob) instead
    of deleting it: an orphaned blob is harmless, a row without its blob is not.
    """
    return isinstance(exc, DBAPIError) and exc.connection_invalidated


async def ping() -> None:
    """One round trip to the database (readiness), without a transaction: on SQLite one
    would wait for the write lock. Raises when it does not answer."""
    async with aread() as conn:
        await conn.execute(text("SELECT 1"))

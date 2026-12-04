"""Database engines and transactions: one driver (psycopg 3), sync and async.

The daemon, the commands and the migrations use the synchronous engine; the API and the
realtime worker the asynchronous one. Both are made lazily from ``DatabaseSettings`` on
first use; a process may configure them first (pool sizes, a test database).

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

from sqlalchemy import Connection, Engine, create_engine
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from specivo_speech.core.settings import DatabaseSettings, load_database_settings
from specivo_speech.core.tenant import TenantContext

APPLICATION_NAME = "specivo-speech"

_sync: Engine | None = None
_async: AsyncEngine | None = None
_hooks: list[Callable[[Engine], None]] = []


def make_sync_engine(settings: DatabaseSettings | None = None, **options: Any) -> Engine:
    """A synchronous engine; ``options`` go to ``create_engine`` (pool sizes, poolclass)."""
    settings = settings or load_database_settings()
    options.setdefault("pool_pre_ping", True)
    options.setdefault("connect_args", {"application_name": APPLICATION_NAME})
    engine = create_engine(settings.database_url, **options)
    for hook in _hooks:
        hook(engine)
    return engine


def make_async_engine(settings: DatabaseSettings | None = None, **options: Any) -> AsyncEngine:
    """An asynchronous engine on the same URL (psycopg's async mode)."""
    settings = settings or load_database_settings()
    options.setdefault("pool_pre_ping", True)
    options.setdefault("connect_args", {"application_name": APPLICATION_NAME})
    engine = create_async_engine(settings.database_url, **options)
    for hook in _hooks:
        hook(engine.sync_engine)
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
        _sync = make_sync_engine(pool_size=2, max_overflow=4, pool_timeout=10)
    return _sync


def async_engine() -> AsyncEngine:
    global _async
    if _async is None:
        _async = make_async_engine(pool_size=10, max_overflow=20, pool_timeout=10)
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
    # The tenant of the unit of work, for row-level security later (the multi-tenant
    # hardening sets it per transaction). Checked now so callers pass it right.
    if tenant is not None and not isinstance(tenant, TenantContext):
        raise TypeError(f"tenant must be a TenantContext, not {type(tenant).__name__}")


@contextmanager
def begin(tenant: TenantContext | None = None) -> Generator[Connection]:
    """One short transaction on the sync engine: commit at the end, roll back on error."""
    _check_tenant(tenant)
    with sync_engine().begin() as conn:
        yield conn


@asynccontextmanager
async def abegin(tenant: TenantContext | None = None) -> AsyncGenerator[AsyncConnection]:
    """One short transaction on the async engine: commit at the end, roll back on error."""
    _check_tenant(tenant)
    async with async_engine().begin() as conn:
        yield conn

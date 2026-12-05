"""Database connection pools of the API and the realtime worker (part of ``core.settings``).

Each process keeps a pool of connections: ``*_DB_POOL_SIZE`` stay open, up to
``*_DB_POOL_MAX_OVERFLOW`` more are opened under load and closed when returned, and a
request that finds none free within ``*_DB_POOL_TIMEOUT_SECS`` answers 503 ``busy`` with
``Retry-After``. The realtime worker's pool is small (key lookups and usage records only)
and its wait short, well inside a recognize request's deadline. The batch daemon, the
housekeeper and the commands use the synchronous engine with its own fixed pool.

Every connection counts against the database's ``max_connections``: the sum over the
processes of size plus overflow must stay below it.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from specivo_speech.core.settings_base import COMMON_CONFIG, SettingsBase

# The bounds of every pool setting: enough for a large host, small enough to catch a typo.
MAX_POOL_SIZE = 200
MAX_POOL_OVERFLOW = 400
MAX_POOL_TIMEOUT_SECS = 120.0


def pool_options(size: int, max_overflow: int, timeout_secs: float) -> dict[str, Any]:
    """The keyword arguments of ``store.engine.make_async_engine`` for a pool."""
    return {"pool_size": size, "max_overflow": max_overflow, "pool_timeout": timeout_secs}


class ApiPoolSettings(SettingsBase):
    """The API process's pool (uploads, lists, the status: many short transactions)."""

    model_config = COMMON_CONFIG

    api_db_pool_size: int = Field(default=10, ge=1, le=MAX_POOL_SIZE, alias="API_DB_POOL_SIZE")
    api_db_pool_max_overflow: int = Field(default=20, ge=0, le=MAX_POOL_OVERFLOW, alias="API_DB_POOL_MAX_OVERFLOW")
    api_db_pool_timeout_secs: float = Field(
        default=10.0, gt=0, le=MAX_POOL_TIMEOUT_SECS, alias="API_DB_POOL_TIMEOUT_SECS"
    )

    def api_pool_options(self) -> dict[str, Any]:
        return pool_options(self.api_db_pool_size, self.api_db_pool_max_overflow, self.api_db_pool_timeout_secs)


class RealtimePoolSettings(SettingsBase):
    """The realtime worker's pool. ``RealtimeSettings`` also checks that the wait is shorter
    than ``RECOGNIZE_DEADLINE_SECONDS``."""

    model_config = COMMON_CONFIG

    realtime_db_pool_size: int = Field(default=2, ge=1, le=MAX_POOL_SIZE, alias="REALTIME_DB_POOL_SIZE")
    realtime_db_pool_max_overflow: int = Field(
        default=4, ge=0, le=MAX_POOL_OVERFLOW, alias="REALTIME_DB_POOL_MAX_OVERFLOW"
    )
    realtime_db_pool_timeout_secs: float = Field(
        default=3.0, gt=0, le=MAX_POOL_TIMEOUT_SECS, alias="REALTIME_DB_POOL_TIMEOUT_SECS"
    )

    def realtime_pool_options(self) -> dict[str, Any]:
        return pool_options(
            self.realtime_db_pool_size, self.realtime_db_pool_max_overflow, self.realtime_db_pool_timeout_secs
        )

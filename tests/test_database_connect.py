"""Both drivers connect with a password that a hand-built connection string would break."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import psycopg2
import pytest
from psycopg2 import sql
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from specivo_speech.core.settings import DatabaseSettings, Settings
from specivo_speech.store.migrate import status
from tests.conftest import TEST_PG_PARAMS

# Space, @, /, : and % in one password.
PASSWORD = "a b@c/d:e%41f"


@pytest.fixture
def awkward_role() -> Iterator[str]:
    """A throw-away login role whose password holds every awkward character.

    Dropped in ``finally`` (if it exists), so a failure half-way never leaves it behind.
    """
    role = f"speech_url_{uuid.uuid4().hex[:8]}"
    name = sql.Identifier(role)
    admin = psycopg2.connect(**TEST_PG_PARAMS)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD %s").format(name), (PASSWORD,))
            cur.execute(sql.SQL("GRANT SELECT ON schema_migrations TO {}").format(name))
        yield role
    finally:
        with admin.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            if cur.fetchone():
                cur.execute(sql.SQL("DROP OWNED BY {}").format(name))
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(name))
        admin.close()


def _settings(cls, role: str):
    """Settings of ``role`` on the test database: the same host and port as the admin."""
    return cls(
        ENVIRONMENT="production",
        POSTGRES_HOST=TEST_PG_PARAMS["host"],
        POSTGRES_PORT=TEST_PG_PARAMS["port"],
        POSTGRES_USER=role,
        POSTGRES_PASSWORD=PASSWORD,
        POSTGRES_DB=TEST_PG_PARAMS["dbname"],
    )


def test_psycopg2_connects_with_keyword_arguments(awkward_role: str) -> None:
    conn = psycopg2.connect(**_settings(DatabaseSettings, awkward_role).psycopg_params())
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_user")
            assert cur.fetchone() == (awkward_role,)
    finally:
        conn.close()


def test_migration_runner_connects_with_the_settings(awkward_role: str) -> None:
    states = status(_settings(DatabaseSettings, awkward_role).psycopg_params())
    assert states and {state for _, _, state in states} == {"applied"}


async def test_sqlalchemy_connects_with_the_built_url(awkward_role: str) -> None:
    engine = create_async_engine(_settings(Settings, awkward_role).database_url)
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("SELECT current_user"))).scalar_one() == awkward_role
    finally:
        await engine.dispose()

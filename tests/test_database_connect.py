"""Both drivers connect with a password that a hand-built connection string would break."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import psycopg2
import pytest
from psycopg2 import sql
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from specivo_speech.core.settings import DatabaseSettings, Settings
from specivo_speech.store.migrate import status
from tests.conftest import TEST_PG_DSN

# Space, @, /, : and % in one password.
PASSWORD = "a b@c/d:e%41f"


@pytest.fixture
def awkward_role() -> Iterator[str]:
    """A throw-away login role whose password holds every awkward character."""
    role = f"speech_url_{uuid.uuid4().hex[:8]}"
    admin = psycopg2.connect(TEST_PG_DSN)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD %s").format(sql.Identifier(role)), (PASSWORD,))
            cur.execute(sql.SQL("GRANT SELECT ON schema_migrations TO {}").format(sql.Identifier(role)))
        yield role
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            cur.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
    finally:
        admin.close()


def _settings(cls, role: str):
    return cls(
        ENVIRONMENT="production",
        POSTGRES_HOST=os.environ.get("POSTGRES_HOST", "localhost"),
        POSTGRES_PORT=int(os.environ.get("POSTGRES_PORT", "5455")),
        POSTGRES_USER=role,
        POSTGRES_PASSWORD=PASSWORD,
        POSTGRES_DB=os.environ.get("POSTGRES_DB", "transcribe"),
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

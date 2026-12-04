"""The one driver connects, sync and async, with a password a hand-built URL would break."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.pool import NullPool

from specivo_speech.core.settings import DatabaseSettings
from specivo_speech.store import guard
from specivo_speech.store.engine import make_async_engine, make_sync_engine
from specivo_speech.store.migrate import current_revision, head_revision
from tests.conftest import TEST_PG_HOST, TEST_PG_PORT

# Space, @, /, : and % in one password.
PASSWORD = "a b@c/d:e%41f"


@pytest.fixture
def awkward_role(store_engines: Engine) -> Iterator[str]:
    """A throw-away login role whose password holds every awkward character.

    Dropped in ``finally`` (if it exists), so a failure half-way never leaves it behind.
    """
    role = f"speech_url_{uuid.uuid4().hex[:8]}"
    with guard.unguarded(), store_engines.begin() as conn:
        conn.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{PASSWORD}'"))
        conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
        conn.execute(text(f"GRANT SELECT ON alembic_version TO {role}"))
    try:
        yield role
    finally:
        with guard.unguarded(), store_engines.begin() as conn:
            if conn.execute(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": role}).first():
                conn.execute(text(f"DROP OWNED BY {role}"))
            conn.execute(text(f"DROP ROLE IF EXISTS {role}"))


def _settings(role: str) -> DatabaseSettings:
    return DatabaseSettings(
        ENVIRONMENT="production",
        POSTGRES_HOST=TEST_PG_HOST,
        POSTGRES_PORT=TEST_PG_PORT,
        POSTGRES_USER=role,
        POSTGRES_PASSWORD=PASSWORD,
        POSTGRES_DB="transcribe",
    )


def test_the_url_uses_psycopg_3(awkward_role: str) -> None:
    assert _settings(awkward_role).database_url.drivername == "postgresql+psycopg"


def test_sync_engine_connects_with_the_built_url(awkward_role: str) -> None:
    engine = make_sync_engine(_settings(awkward_role), poolclass=NullPool)
    try:
        with guard.unguarded(), engine.connect() as conn:
            assert conn.execute(text("SELECT current_user")).scalar_one() == awkward_role
        assert current_revision(engine) == head_revision()
    finally:
        engine.dispose()


async def test_async_engine_connects_with_the_built_url(awkward_role: str) -> None:
    engine = make_async_engine(_settings(awkward_role), poolclass=NullPool)
    try:
        with guard.unguarded():
            async with engine.connect() as conn:
                assert (await conn.execute(text("SELECT current_user"))).scalar_one() == awkward_role
    finally:
        await engine.dispose()

"""Shared fixtures for API tests.

Uses the running postgres container (docker compose up postgres).
Tables are truncated before each test for full isolation.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from specivo_speech.core import settings as _settings_module


def _ignore_dotenv() -> None:
    """Never read a developer's .env: tests see only their own environment.

    Tests of the .env reading pass ``_env_file=`` explicitly, which still works.
    """
    for cls in (
        _settings_module.DatabaseSettings,
        _settings_module.DataDirSettings,
        _settings_module.ProxySettings,
        _settings_module.Settings,
        _settings_module.RealtimeSettings,
        _settings_module.EngineSettings,
        _settings_module.DaemonSettings,
    ):
        cls.model_config["env_file"] = None


_ignore_dotenv()

# Set test env vars before importing app modules
os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("POSTGRES_HOST", "localhost")
os.environ.setdefault("POSTGRES_PORT", "5455")
os.environ.setdefault("POSTGRES_USER", "transcribe")
os.environ.setdefault("POSTGRES_PASSWORD", "devpassword")
os.environ.setdefault("POSTGRES_DB", "transcribe")

from specivo_speech.api.database import get_db
from specivo_speech.api.main import app
from specivo_speech.core import keys
from specivo_speech.core.settings import Settings, get_settings

# A scoped key with the admin scope (every scope), stored by the `client` fixture.
TEST_API_KEY = keys.KEY_PREFIX + "test-admin-key-for-the-api-tests"
# The one source of the test database's address: POSTGRES_HOST / POSTGRES_PORT.
TEST_PG_HOST = os.environ.get("POSTGRES_HOST", "localhost")
_PG_PORT = os.environ.get("POSTGRES_PORT", "5455")
TEST_PG_PORT = int(_PG_PORT)
# psycopg2.connect keyword arguments of the test database (the migration runner takes these).
TEST_PG_PARAMS: dict[str, str | int] = {
    "host": TEST_PG_HOST,
    "port": TEST_PG_PORT,
    "user": "transcribe",
    "password": "devpassword",
    "dbname": "transcribe",
}
TEST_DB_URL = f"postgresql+asyncpg://transcribe:devpassword@{TEST_PG_HOST}:{_PG_PORT}/transcribe"
TEST_PG_DSN = f"host={TEST_PG_HOST} port={_PG_PORT} user=transcribe password=devpassword dbname=transcribe"


def get_test_settings() -> Settings:
    # Settings are found by their variable names only (no field names).
    return Settings(
        ENVIRONMENT="production",
        POSTGRES_HOST=TEST_PG_HOST,
        POSTGRES_PORT=TEST_PG_PORT,
        POSTGRES_USER="transcribe",
        POSTGRES_PASSWORD="devpassword",
        POSTGRES_DB="transcribe",
        UPLOADS_DIR="/tmp/test-uploads",
        TRANSCRIPTS_DIR="/tmp/test-transcripts",
    )


@pytest.fixture(autouse=True)
def _no_dotenv() -> None:
    """Re-applied per test, in case a test changed a class's configuration."""
    _ignore_dotenv()


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema() -> None:
    """Bring the test database to the current schema once per test session."""
    from specivo_speech.store.migrate import run_migrations

    run_migrations(TEST_PG_PARAMS)


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession]:
    """Create a fresh session per test with table truncation for isolation."""
    engine = create_async_engine(TEST_DB_URL)

    async with engine.begin() as conn:
        # Truncate all tables and re-insert default settings
        await conn.execute(
            text("TRUNCATE logs, files, queues, settings, api_keys, api_clients RESTART IDENTITY CASCADE")
        )
        await conn.execute(
            text("""
            INSERT INTO settings (key, value) VALUES
                ('daemon_status', 'stopped'),
                ('models_loaded', 'false'),
                ('current_file_id', ''),
                ('log_retention_days', '30'),
                ('default_language', 'auto'),
                ('default_quality', 'best'),
                ('delete_source_after_complete', 'true'),
                ('after_processed', 'keep_locally'),
                ('whisper_model', 'large-v3'),
                ('whisper_models_dir', ''),
                ('device', 'cuda'),
                ('compute_type', 'float16'),
                ('default_model', 'whisper-large-v3'),
                ('enabled_models', '')
        """)
        )

    session = AsyncSession(bind=engine, expire_on_commit=False)
    try:
        yield session
    finally:
        await session.close()
        await engine.dispose()


async def _store_test_key(db_session: AsyncSession) -> None:
    """Store TEST_API_KEY as the key of an admin client (``auth_headers()`` sends it)."""
    client_id = (
        await db_session.execute(
            text("INSERT INTO api_clients (name, scopes) VALUES ('api-tests', ARRAY['admin']) RETURNING id")
        )
    ).scalar_one()
    await db_session.execute(
        text("INSERT INTO api_keys (client_id, prefix, key_hash) VALUES (:client_id, :prefix, :key_hash)"),
        {"client_id": client_id, "prefix": keys.key_prefix(TEST_API_KEY), "key_hash": keys.hash_key(TEST_API_KEY)},
    )
    await db_session.commit()


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient]:
    """Async HTTP client with DB session override; ``auth_headers()`` carries an admin key."""
    await _store_test_key(db_session)

    async def _override_get_db() -> AsyncGenerator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = get_test_settings

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def unauth_client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient]:
    """HTTP client without auth header, still with DB override."""

    async def _override_get_db() -> AsyncGenerator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_settings] = get_test_settings

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

    app.dependency_overrides.clear()


def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_API_KEY}"}


async def create_queue(client: AsyncClient, name: str | None = None, **kwargs) -> dict:
    """Helper: create a queue and return the response JSON."""
    payload = {"name": name or f"q-{uuid.uuid4().hex[:8]}", **kwargs}
    resp = await client.post("/api/v1/queues", json=payload, headers=auth_headers())
    assert resp.status_code == 201, resp.text
    return resp.json()


async def upload_file(
    client: AsyncClient,
    queue_name: str,
    filename: str = "test.mp3",
    content: bytes = b"fake audio data",
    **form_fields,
) -> dict:
    """Helper: upload a file and return the response JSON."""
    data = {"queue_name": queue_name, **form_fields}
    files = {"file": (filename, content, "audio/mpeg")}
    resp = await client.post("/api/v1/files/upload", data=data, files=files, headers=auth_headers())
    assert resp.status_code == 201, resp.text
    return resp.json()

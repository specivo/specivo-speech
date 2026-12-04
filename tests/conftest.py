"""Shared fixtures: the test database, two tenants, HTTP clients.

The schema is built once per session by the Alembic migrations (into an emptied
``public`` schema). Every statement the store executes passes the tenant guard
(``store.guard``); tests that set up or inspect rows directly use ``unguarded()``.
Tables are truncated before each test that uses the database.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine, text
from sqlalchemy.pool import NullPool

from specivo_speech.core import settings as _settings_module


def _ignore_dotenv() -> None:
    """Never read a developer's .env: tests see only their own environment.

    Tests of the .env reading pass ``_env_file=`` explicitly, which still works.
    """
    for cls in (
        _settings_module.DatabaseSettings,
        _settings_module.DataDirSettings,
        _settings_module.ProxySettings,
        _settings_module.JobSettings,
        _settings_module.Settings,
        _settings_module.RealtimeSettings,
        _settings_module.EngineSettings,
        _settings_module.QueueSettings,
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

from specivo_speech.api.main import app
from specivo_speech.core import keys
from specivo_speech.core.settings import DatabaseSettings, Settings, get_settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store import engine as store_engine
from specivo_speech.store import guard
from specivo_speech.store.repos import keys as key_repo
from specivo_speech.store.repos import tenants as tenant_repo
from specivo_speech.store.tables import metadata

# The one source of the test database's address: POSTGRES_HOST / POSTGRES_PORT.
TEST_PG_HOST = os.environ.get("POSTGRES_HOST", "localhost")
TEST_PG_PORT = int(os.environ.get("POSTGRES_PORT", "5455"))

# The admin key of tenant "north" that ``auth_headers()`` sends (stored by ``client``).
TEST_API_KEY = keys.KEY_PREFIX + "north-admin-key-for-the-api-tests-0001"
OTHER_API_KEY = keys.KEY_PREFIX + "south-admin-key-for-the-api-tests-0002"
# The deployment operator's key (``operator`` scope only), kept in tenant "north".
OPERATOR_API_KEY = keys.KEY_PREFIX + "operator-key-for-the-api-tests-000003"


def database_settings() -> DatabaseSettings:
    return DatabaseSettings(
        ENVIRONMENT="development",
        POSTGRES_HOST=TEST_PG_HOST,
        POSTGRES_PORT=TEST_PG_PORT,
        POSTGRES_USER="transcribe",
        POSTGRES_PASSWORD="devpassword",
        POSTGRES_DB="transcribe",
    )


def get_test_settings(data_dir: Path | None = None) -> Settings:
    base = data_dir or Path("/tmp/specivo-speech-tests")
    # Settings are found by their variable names only (no field names).
    return Settings(
        ENVIRONMENT="production",
        POSTGRES_HOST=TEST_PG_HOST,
        POSTGRES_PORT=TEST_PG_PORT,
        POSTGRES_USER="transcribe",
        POSTGRES_PASSWORD="devpassword",
        POSTGRES_DB="transcribe",
        UPLOADS_DIR=str(base / "uploads"),
        TRANSCRIPTS_DIR=str(base / "transcripts"),
    )


def make_test_engine() -> Engine:
    """A guarded sync engine on the test database without a pool."""
    return store_engine.make_sync_engine(database_settings(), poolclass=NullPool)


def reset_schema(eng: Engine) -> None:
    """Empty ``public`` and migrate it to the newest revision."""
    from specivo_speech.store.migrate import run_migrations

    with guard.unguarded(), eng.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    run_migrations(eng)


@pytest.fixture(autouse=True)
def _no_dotenv() -> None:
    """Re-applied per test, in case a test changed a class's configuration."""
    _ignore_dotenv()


@pytest.fixture(scope="session")
def store_engines() -> Iterator[Engine]:
    """Guarded engines for the store (async without a pool: each test has its own loop)."""
    store_engine.add_engine_hook(guard.install)
    sync = store_engine.make_sync_engine(database_settings(), pool_size=2, max_overflow=4)
    async_ = store_engine.make_async_engine(database_settings(), poolclass=NullPool)
    store_engine.configure(sync=sync, async_=async_)
    reset_schema(sync)
    yield sync
    sync.dispose()


def truncate_all(eng: Engine) -> None:
    names = ", ".join(t.name for t in reversed(metadata.sorted_tables))
    with guard.unguarded(), eng.begin() as conn:
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


@pytest.fixture
def db(store_engines: Engine) -> Engine:
    """An empty database (every table truncated); returns the sync engine."""
    truncate_all(store_engines)
    return store_engines


@dataclass(frozen=True)
class Tenant:
    id: uuid.UUID
    name: str
    context: TenantContext


def make_tenant(name: str, default_language: str | None = None) -> Tenant:
    with store_engine.begin() as conn:
        row = tenant_repo.create(conn, name=name, default_language=default_language)
    return Tenant(row.id, row.name, TenantContext(row.id))


def store_key(tenant: Tenant, key: str, scopes: list[str], name: str = "tests") -> uuid.UUID:
    """Store ``key`` as a key of ``tenant`` (the repository makes random keys)."""
    from unittest import mock

    with mock.patch.object(keys, "generate_key", return_value=key), store_engine.begin() as conn:
        row, _ = key_repo.create(conn, tenant.context, name=name, scopes=scopes)
    return row.id


@pytest.fixture
def north(db: Engine) -> Tenant:
    return make_tenant("north")


@pytest.fixture
def south(db: Engine) -> Tenant:
    return make_tenant("south", default_language="th")


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    return get_test_settings(tmp_path)


@pytest_asyncio.fixture
async def client(north: Tenant, south: Tenant, test_settings: Settings) -> AsyncGenerator[AsyncClient]:
    """HTTP client; ``auth_headers()`` is an admin key of ``north``, ``other_headers()`` of
    ``south``, ``operator_headers()`` the operator's key."""
    store_key(north, TEST_API_KEY, ["admin"])
    store_key(south, OTHER_API_KEY, ["admin"])
    store_key(north, OPERATOR_API_KEY, [keys.OPERATOR], name="operator")
    app.dependency_overrides[get_settings] = lambda: test_settings
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def unauth_client(db: Engine, test_settings: Settings) -> AsyncGenerator[AsyncClient]:
    """HTTP client with no key stored."""
    app.dependency_overrides[get_settings] = lambda: test_settings
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.clear()


def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_API_KEY}"}


def other_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {OTHER_API_KEY}"}


def operator_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {OPERATOR_API_KEY}"}


async def upload_file(
    client: AsyncClient,
    queue_name: str | None = None,
    filename: str = "test.mp3",
    content: bytes = b"fake audio data",
    headers: dict[str, str] | None = None,
    **form_fields: str,
) -> dict:
    """Upload a file and return the response JSON (``file_id`` is the job's id)."""
    data = {**form_fields}
    if queue_name is not None:
        data["queue_name"] = queue_name
    files = {"file": (filename, content, "audio/mpeg")}
    resp = await client.post("/api/v1/files/upload", data=data, files=files, headers=headers or auth_headers())
    assert resp.status_code == 201, resp.text
    return resp.json()

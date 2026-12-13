"""Shared fixtures: the test database, two tenants, HTTP clients.

The schema is built once per session by the Alembic migrations, into an emptied database:
PostgreSQL, or a SQLite file with ``SPEECH_TEST_DB=sqlite`` (``tests.databases``). Every
statement the store executes passes the tenant guard (``store.guard``); tests that set up or
inspect rows directly use ``unguarded()``.
Tables are truncated before each test that uses the database.
"""

from __future__ import annotations

import os
import sys
import threading
import uuid
from collections.abc import AsyncGenerator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Engine
from sqlalchemy.pool import NullPool

from specivo_speech.core import settings as _settings_module
from tests import databases
from tests.fake_clock import FakeClock


def _ignore_dotenv() -> None:
    """Never read a developer's .env: tests see only their own environment.

    Tests of the .env reading pass ``_env_file=`` explicitly, which still works.
    """
    for cls in (
        _settings_module.DatabaseSettings,
        _settings_module.BlobSettings,
        _settings_module.BlobSweepSettings,
        _settings_module.ProxySettings,
        _settings_module.JobSettings,
        _settings_module.Settings,
        _settings_module.RealtimeSettings,
        _settings_module.EngineSettings,
        _settings_module.QueueSettings,
        _settings_module.MediaSettings,
        _settings_module.SandboxSettings,
        _settings_module.DaemonSettings,
        _settings_module.RetentionSettings,
        _settings_module.HousekeeperSettings,
    ):
        cls.model_config["env_file"] = None


_ignore_dotenv()

# Set test env vars before importing app modules. DATABASE_URL is the database the code
# under test connects to: the tmpfs test database (make test-db-up), or PgBouncer in front of
# it (make test-pgbouncer, which also sets SPEECH_TEST_POOLER and TEST_DIRECT_DATABASE_URL).
os.environ.setdefault("ENVIRONMENT", "development")
if databases.ON_SQLITE:
    databases.use_sqlite()
else:
    os.environ.setdefault("DATABASE_URL", "postgresql://localhost:5455/transcribe")
    os.environ.setdefault("DATABASE_USER", "transcribe")
    os.environ.setdefault("DATABASE_PASSWORD", "devpassword")
if os.environ.get("SPEECH_TEST_POOLER"):
    os.environ.setdefault("DATABASE_POOLER", os.environ["SPEECH_TEST_POOLER"])


from specivo_speech.api.main import app
from specivo_speech.core import keys
from specivo_speech.core.settings import DatabaseSettings, Settings, get_settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store import engine as store_engine
from specivo_speech.store import guard
from specivo_speech.store.repos import keys as key_repo
from specivo_speech.store.repos import tenants as tenant_repo
from specivo_speech.store.tables import metadata


@pytest.fixture(scope="session", autouse=True)
def _models_dir_of_the_tests(tmp_path_factory) -> Iterator[None]:
    """No test reaches the developer's models directory (the native default under HOME)."""
    previous = os.environ.get("MODELS_DIR")
    os.environ["MODELS_DIR"] = str(tmp_path_factory.mktemp("models"))
    yield
    if previous is None:
        os.environ.pop("MODELS_DIR", None)
    else:
        os.environ["MODELS_DIR"] = previous


_MODELS_ENV_VARS = (
    "HF_HOME",
    "HF_HUB_CACHE",
    "HF_ASSETS_CACHE",
    "HF_XET_CACHE",
    "TORCH_HOME",
    "XDG_CACHE_HOME",
    "HF_HUB_OFFLINE",
    "PYANNOTE_METRICS_ENABLED",
    "HF_HUB_DISABLE_TELEMETRY",
    "NLTK_DATA",
    "HUGGINGFACE_HUB_CACHE",
    "TRANSFORMERS_CACHE",
    "PYTORCH_TRANSFORMERS_CACHE",
    "PYTORCH_PRETRAINED_BERT_CACHE",
    "MODELS_READ_ONLY",
)


@pytest.fixture
def environ(monkeypatch) -> Iterator[pytest.MonkeyPatch]:
    """The test starts without the variables ``core.models_dir.prepare`` sets or removes;
    they come back afterwards."""
    saved = dict(os.environ)
    for name in _MODELS_ENV_VARS:
        os.environ.pop(name, None)
    yield monkeypatch
    os.environ.clear()
    os.environ.update(saved)


# The one source of the test database's address: DATABASE_URL (maybe through a pooler), and
# the database itself, direct (MIGRATION_DATABASE_URL tests; the same without a pooler).
TEST_DATABASE_URL = os.environ["DATABASE_URL"]
TEST_DIRECT_DATABASE_URL = os.environ.get("TEST_DIRECT_DATABASE_URL") or TEST_DATABASE_URL
# What sits in front of the test database: "" (nothing), "transaction" or "session".
TEST_POOLER = os.environ.get("SPEECH_TEST_POOLER", "")

# The admin key of tenant "north" that ``auth_headers()`` sends (stored by ``client``).
TEST_API_KEY = keys.KEY_PREFIX + "north-admin-key-for-the-api-tests-0001"
OTHER_API_KEY = keys.KEY_PREFIX + "south-admin-key-for-the-api-tests-0002"
# The deployment operator's key (``operator`` scope only), kept in tenant "north".
OPERATOR_API_KEY = keys.KEY_PREFIX + "operator-key-for-the-api-tests-000003"


# The key that seals secrets in the tests (SPEECH_SECRET_KEY).
TEST_SECRET_KEY = "test-secret-key-for-sealing-webhook-secrets-0001"


def database_env(user: str = "transcribe", password: str = "devpassword", **extra: str) -> dict[str, Any]:
    """The ``DATABASE_*`` variables of the test database for ``user``."""
    env = {
        "DATABASE_URL": TEST_DATABASE_URL,
        "DATABASE_USER": user,
        "DATABASE_PASSWORD": password,
        "DATABASE_POOLER": TEST_POOLER or "none",
    }
    return {**env, **extra}


def database_settings(user: str = "transcribe", password: str = "devpassword", **extra: str) -> DatabaseSettings:
    return DatabaseSettings(ENVIRONMENT="development", **database_env(user, password, **extra))


def get_test_settings(data_dir: Path | None = None) -> Settings:
    base = data_dir or Path("/tmp/specivo-speech-tests")
    # Settings are found by their variable names only (no field names).
    return Settings(
        ENVIRONMENT="production",
        **database_env(),
        BLOB_LOCAL_DIR=str(base / "blobs"),
        SPEECH_SECRET_KEY=TEST_SECRET_KEY,
    )


def make_direct_engine() -> Engine:
    """A sync engine without a pool on the test database itself (no pooler in between)."""
    return store_engine.make_sync_engine(database_settings(DATABASE_URL=TEST_DIRECT_DATABASE_URL), poolclass=NullPool)


def make_test_engine() -> Engine:
    """A guarded sync engine on the test database without a pool."""
    return store_engine.make_sync_engine(database_settings(), poolclass=NullPool)


def reset_schema(eng: Engine) -> None:
    """Empty the database and migrate it to the newest revision."""
    from specivo_speech.store.migrate import run_migrations

    with guard.unguarded():
        databases.drop_everything(eng)
    run_migrations(eng)


def _skip_marked(items: list[pytest.Item], marker: str, reason: str) -> None:
    for item in items:
        if item.get_closest_marker(marker) is not None:
            item.add_marker(pytest.mark.skip(reason=reason))


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Behind a transaction pooler LISTEN cannot work: the tests that need it are skipped
    (``tests/test_pooler.py`` proves the polling that replaces it). On SQLite the tests of
    PostgreSQL's own features are."""
    if databases.ON_SQLITE:
        _skip_marked(items, "pg_only", "a PostgreSQL feature")
    elif TEST_POOLER == "transaction":
        _skip_marked(items, "listen", "LISTEN does not work behind a transaction pooler")


def pytest_unconfigure(config: pytest.Config) -> None:
    databases.clean_up()


@pytest.fixture(autouse=True)
def _no_dotenv() -> None:
    """Re-applied per test, in case a test changed a class's configuration."""
    _ignore_dotenv()


@pytest.fixture(autouse=True)
def _stored_transcripts_are_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every transcript a test stores passes the JSON Schema and the model's rules."""
    from specivo_speech.transcript import storage
    from tests.transcript_checks import assert_valid

    encode = storage.encode

    def checked(document: dict) -> storage.Encoded:
        assert_valid(document)
        return encode(document)

    monkeypatch.setattr(storage, "encode", checked)


@pytest.fixture(autouse=True)
def _own_exception_hooks() -> Iterator[None]:
    """``core.logs.configure`` (a command started in a test) sets the process's hooks."""
    hooks = sys.excepthook, threading.excepthook
    yield
    sys.excepthook, threading.excepthook = hooks


@pytest.fixture(autouse=True)
def _own_engines() -> Iterator[None]:
    """A command run in a test may switch the process to engines of its own (``migrate`` takes
    one without a pool). Left in place, every later transaction of the run would open a
    connection: thousands a minute, more than a published Docker port takes."""
    engines = store_engine._sync, store_engine._async
    yield
    store_engine._sync, store_engine._async = engines


@pytest.fixture(autouse=True)
def _fresh_rate_limits() -> None:
    """The in-process token buckets and the failed-key throttle start empty for every test."""
    from specivo_speech.api import proxy_hint, rate_limit, throttle_audit

    rate_limit.clear()
    proxy_hint.PROXY_HINT.clear()
    throttle_audit.THROTTLE_AUDIT.clear()


@pytest.fixture(autouse=True)
def _fresh_readiness() -> None:
    """``/readyz`` (API and realtime) reuses its result for two seconds: every test probes afresh."""
    from specivo_speech.api.v1.services.status import READY
    from specivo_speech.realtime.main import DATABASE_READY

    READY.clear()
    DATABASE_READY.clear()


@pytest.fixture(scope="session")
def store_engines() -> Iterator[Engine]:
    """Guarded engines for the store (async without a pool: each test has its own loop)."""
    from tests import role_guard

    store_engine.add_engine_hook(guard.install)
    if not databases.ON_SQLITE:  # no roles there
        store_engine.add_engine_hook(role_guard.install)
    sync = store_engine.make_sync_engine(database_settings(), pool_size=2, max_overflow=4)
    async_ = store_engine.make_async_engine(database_settings(), poolclass=NullPool)
    store_engine.configure(sync=sync, async_=async_)
    reset_schema(sync)
    yield sync
    sync.dispose()


# Rows the migrations write and the tests keep: the audit log's one settings row.
_KEPT_TABLES = {"audit_settings"}


def truncate_all(eng: Engine) -> None:
    names = [t.name for t in reversed(metadata.sorted_tables) if t.name not in _KEPT_TABLES]
    with guard.unguarded():
        databases.empty(eng, names)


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
    ``south``, ``operator_headers()`` the operator's key. One live inference worker has
    ``helpers.TEST_MODELS`` installed (submissions are planned against it)."""
    from tests import helpers

    helpers.register_inference_worker()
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


# --- the realtime worker --------------------------------------------------------------------


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """The keep-warm loops sleep on this clock, which only the test moves."""
    clock = FakeClock()
    clock.install(monkeypatch)
    return clock


@pytest.fixture
def no_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    """A keep-warm round is only its recognition (the decode has tests of its own)."""
    from specivo_speech.realtime import audio

    monkeypatch.setattr(audio, "decode", lambda *a, **k: None)


@pytest.fixture
def decoded_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requests with ``_wav()`` get its samples at once: the real decode ran before, so a slow
    ffmpeg takes nothing from a short deadline."""
    from specivo_speech.realtime import audio
    from tests.test_realtime import _wav

    ready = audio.decode(_wav())
    monkeypatch.setattr(audio, "decode", lambda *a, **k: ready)


# --- blob stores ----------------------------------------------------------------------------

# The S3-compatible test server of deploy/test/compose.yml (service test-s3).
TEST_S3_ENDPOINT = os.environ.get("TEST_S3_ENDPOINT", "http://127.0.0.1:9455")
TEST_S3_ACCESS_KEY = "speech-test"
TEST_S3_SECRET_KEY = "speech-test-secret-not-for-production"
TEST_S3_BUCKET = "speech-test"
# The smallest part S3 allows, so multipart uploads are exercised with little data.
TEST_S3_PART_SIZE = 5 * 1024 * 1024


@pytest.fixture(scope="session")
def s3_client():
    """A client of the test server, with the test bucket created. Fails (never skips)
    when the server is down: deselect with -m "not s3" on purpose."""
    from botocore.exceptions import ClientError, EndpointConnectionError

    from specivo_speech.blob.s3 import S3Config, make_client

    client = make_client(
        S3Config(
            bucket=TEST_S3_BUCKET,
            endpoint_url=TEST_S3_ENDPOINT,
            access_key_id=TEST_S3_ACCESS_KEY,
            secret_access_key=TEST_S3_SECRET_KEY,
            max_attempts=1,
        )
    )
    import time

    deadline = time.monotonic() + 15  # the container may have just started
    while True:
        try:
            client.create_bucket(Bucket=TEST_S3_BUCKET)
            return client
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                return client
            raise
        except EndpointConnectionError as exc:
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"S3 test server not reachable at {TEST_S3_ENDPOINT}: run `make test-db-up`"
                ) from exc
            time.sleep(0.5)


def make_s3_store(s3_client, scratch_dir: Path | None = None):
    """An S3 store on the test bucket under a key prefix of its own (tests never see
    each other's blobs)."""
    from specivo_speech.blob.s3 import S3BlobStore, S3Config

    config = S3Config(
        bucket=TEST_S3_BUCKET,
        endpoint_url=TEST_S3_ENDPOINT,
        access_key_id=TEST_S3_ACCESS_KEY,
        secret_access_key=TEST_S3_SECRET_KEY,
        key_prefix=f"run-{uuid.uuid4().hex}/",
        part_size=TEST_S3_PART_SIZE,
    )
    return S3BlobStore(config, scratch_dir=scratch_dir, client=s3_client)


@pytest.fixture(params=["local", pytest.param("s3", marks=pytest.mark.s3)])
def blob_store(request: pytest.FixtureRequest, tmp_path: Path):
    """Each blob store implementation in turn: a directory, and the S3 test server."""
    from specivo_speech.blob.local import LocalBlobStore

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    if request.param == "local":
        return LocalBlobStore(tmp_path / "blobs", scratch_dir=scratch)
    return make_s3_store(request.getfixturevalue("s3_client"), scratch_dir=scratch)

"""Database settings: DATABASE_URL and MIGRATION_DATABASE_URL, the credentials, the password
file, the worker pool, TLS to the test database, and the migration path."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from specivo_speech.core.settings import ConfigurationError, DaemonSettings, DatabaseSettings
from specivo_speech.core.settings_database import parse_database_url
from specivo_speech.store import guard
from specivo_speech.store.engine import make_migration_engine, make_sync_engine
from tests.conftest import TEST_DIRECT_DATABASE_URL, TEST_POOLER, database_settings

_VARS = (
    "DATABASE_URL",
    "DATABASE_USER",
    "DATABASE_PASSWORD",
    "DATABASE_PASSWORD_FILE",
    "DATABASE_POOLER",
    "MIGRATION_DATABASE_URL",
    "QUEUE_LISTEN",
    "ENVIRONMENT",
)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    for name in _VARS:
        monkeypatch.delenv(name, raising=False)
    yield monkeypatch


# --- the URL --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "host", "port", "database"),
    [
        ("postgresql://db.example.test/speech", "db.example.test", None, "speech"),
        ("postgres://db.example.test:6432/speech", "db.example.test", 6432, "speech"),
        ("postgresql+psycopg://[::1]:5433/speech", "::1", 5433, "speech"),
        ("postgresql:///speech?host=/run/postgresql", None, None, "speech"),
    ],
)
def test_postgresql_urls_are_accepted(url: str, host: str | None, port: int | None, database: str) -> None:
    address = parse_database_url(url)
    assert (address.driver, address.host, address.port, address.database) == (
        "postgresql+psycopg",
        host,
        port,
        database,
    )


def test_libpq_parameters_pass_through_unchanged() -> None:
    address = parse_database_url(
        "postgresql://db.example.test/speech?sslmode=verify-full&sslrootcert=/run/secrets/ca.pem"
        "&target_session_attrs=read-write&options=-c%20statement_timeout%3D0"
    )
    url = address.url("speech_api", "secret")
    assert dict(url.query) == {
        "sslmode": "verify-full",
        "sslrootcert": "/run/secrets/ca.pem",
        "target_session_attrs": "read-write",
        "options": "-c statement_timeout=0",
    }
    assert address.param("sslmode") == "verify-full" and address.param("sslcert") is None


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://speech:secret@db.example.test/speech",
        "postgresql://speech@db.example.test/speech",
        "postgresql://db.example.test/speech?password=secret",
        "postgresql://db.example.test/speech?user=speech",
    ],
)
def test_credentials_in_the_url_are_refused(env: pytest.MonkeyPatch, url: str) -> None:
    env.setenv("DATABASE_URL", url)
    with pytest.raises(ConfigurationError, match="DATABASE_USER") as caught:
        DatabaseSettings()
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://db.example.test/speech?sslpassword=secret",
        "postgresql://db.example.test/speech?passfile=/run/secrets/pgpass",
        "postgresql://db.example.test/speech?service=speech",
    ],
)
def test_files_and_services_that_hold_credentials_are_refused(env: pytest.MonkeyPatch, url: str) -> None:
    env.setenv("DATABASE_URL", url)
    with pytest.raises(ConfigurationError, match="must not hold credentials"):
        DatabaseSettings()


@pytest.mark.parametrize(
    "query",
    ["%20password=secret", "%20sslmode=disable", "sslmode%00=disable", "SSLMODE=disable", "ssl-mode=disable", "=x"],
)
def test_a_parameter_name_libpq_could_read_otherwise_is_refused(env: pytest.MonkeyPatch, query: str) -> None:
    """A key with a space, an escape or capitals is refused, not guessed at: the check and
    libpq must read the same parameter."""
    env.setenv("DATABASE_URL", f"postgresql://db.example.test/speech?{query}")
    with pytest.raises(ConfigurationError, match="not a libpq parameter name"):
        DatabaseSettings()


@pytest.mark.parametrize(
    ("url", "hosts", "local"),
    [
        ("postgresql://postgres/speech", ["postgres"], True),
        ("postgresql:///speech", [None], True),
        ("postgresql:///speech?host=db.remote.example", ["db.remote.example"], False),
        ("postgresql://postgres/speech?host=a.example,b.example", ["a.example", "b.example"], False),
        ("postgresql://postgres/speech?hostaddr=192.0.2.10", ["192.0.2.10"], False),
        ("postgresql://db.remote.example/speech?host=/run/postgresql", ["/run/postgresql"], True),
        ("postgresql://db.remote.example/speech?host=x&host=127.0.0.1", ["127.0.0.1"], True),  # the last one wins
    ],
)
def test_the_hosts_libpq_connects_to(url: str, hosts: list, local: bool) -> None:
    address = parse_database_url(url)
    assert address.hosts() == hosts
    assert address.is_local() is local


@pytest.mark.parametrize("url", ["sqlite:///data/speech.db", "mysql://db.example.test/speech", "db.example.test"])
def test_other_schemes_are_refused(env: pytest.MonkeyPatch, url: str) -> None:
    env.setenv("DATABASE_URL", url)
    with pytest.raises(ConfigurationError, match="PostgreSQL"):
        DatabaseSettings()


@pytest.mark.parametrize(
    "url", ["postgresql://db.example.test", "postgresql://db.example.test/a/b", "postgresql://db.example.test:x/s"]
)
def test_a_url_needs_one_database_and_a_numeric_port(env: pytest.MonkeyPatch, url: str) -> None:
    env.setenv("MIGRATION_DATABASE_URL", url)
    with pytest.raises(ConfigurationError, match="MIGRATION_DATABASE_URL"):
        DatabaseSettings()


def test_without_database_url_a_process_refuses_to_start(env: pytest.MonkeyPatch) -> None:
    env.setenv("ENVIRONMENT", "development")
    settings = DatabaseSettings()  # loading alone needs no database (doctor --no-database, --help)
    with pytest.raises(ConfigurationError, match="DATABASE_URL is not set"):
        settings.require_database_password()


def test_the_migration_url_falls_back_to_database_url(env: pytest.MonkeyPatch) -> None:
    env.setenv("DATABASE_URL", "postgresql://pgbouncer:6432/speech")
    env.setenv("DATABASE_USER", "speech")
    env.setenv("DATABASE_PASSWORD", "secret")
    settings = DatabaseSettings()
    assert not settings.has_migration_url
    assert settings.migration_url.render_as_string(False) == settings.database_url.render_as_string(False)
    env.setenv("MIGRATION_DATABASE_URL", "postgresql://postgres:5432/speech?sslmode=disable")
    settings = DatabaseSettings()
    assert settings.has_migration_url
    assert (settings.migration_url.host, settings.migration_url.port) == ("postgres", 5432)
    assert (settings.migration_url.username, settings.migration_url.password) == ("speech", "secret")
    assert settings.database_url.host == "pgbouncer"


def test_no_settings_repr_shows_the_url(env: pytest.MonkeyPatch) -> None:
    env.setenv("DATABASE_URL", "postgresql://db.example.test/speech")
    env.setenv("MIGRATION_DATABASE_URL", "postgresql://direct.example.test/speech")
    for shown in (repr(DaemonSettings()), str(DaemonSettings())):
        assert "example.test" not in shown


# --- the password file ----------------------------------------------------------------------


def _password_file(tmp_path: Path, content: str, mode: int) -> Path:
    path = tmp_path / "db-password"
    path.write_text(content)
    path.chmod(mode)
    return path


def test_the_password_file_wins_and_loses_its_line_break(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env.setenv("DATABASE_URL", "postgresql://db.example.test/speech")
    env.setenv("DATABASE_PASSWORD", "from-the-variable")
    env.setenv("DATABASE_PASSWORD_FILE", str(_password_file(tmp_path, "from-the-file\n", 0o400)))
    settings = DatabaseSettings()
    assert settings.password() == "from-the-file"
    settings.require_database_password()
    assert settings.database_url.password is None  # read per connection, never kept in the URL


@pytest.mark.parametrize("mode", [0o644, 0o604, 0o620, 0o602])
def test_a_password_file_others_can_read_or_write_is_refused(env, tmp_path: Path, mode: int) -> None:
    env.setenv("DATABASE_URL", "postgresql://db.example.test/speech")
    env.setenv("DATABASE_PASSWORD_FILE", str(_password_file(tmp_path, "a-real-secret", mode)))
    with pytest.raises(ConfigurationError, match="DATABASE_PASSWORD_FILE") as caught:
        DatabaseSettings().require_database_password()
    assert "a-real-secret" not in str(caught.value)


def test_a_missing_password_file_is_refused(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env.setenv("DATABASE_URL", "postgresql://db.example.test/speech")
    env.setenv("DATABASE_PASSWORD_FILE", str(tmp_path / "missing"))
    with pytest.raises(ConfigurationError, match="DATABASE_PASSWORD_FILE cannot be read"):
        DatabaseSettings().require_database_password()


def test_an_empty_password_file_is_refused_outside_development(env, tmp_path: Path) -> None:
    env.setenv("DATABASE_URL", "postgresql://db.example.test/speech")
    env.setenv("ENVIRONMENT", "production")
    env.setenv("DATABASE_PASSWORD_FILE", str(_password_file(tmp_path, "\n", 0o400)))
    with pytest.raises(ConfigurationError, match="DATABASE_PASSWORD_FILE: the database password is unset"):
        DatabaseSettings().require_database_password()


def test_the_engine_reads_the_password_file_for_every_new_connection(db, tmp_path: Path) -> None:
    """A sidecar rewrites the file (a fresh token): the next connection uses the new one."""
    path = _password_file(tmp_path, "wrong-password", 0o600)
    settings = database_settings(DATABASE_PASSWORD_FILE=str(path))
    engine = make_sync_engine(settings, poolclass=NullPool)
    try:
        with pytest.raises(OperationalError), guard.unguarded(), engine.connect():
            pass
        path.write_text("devpassword\n")
        with guard.unguarded(), engine.connect() as conn:
            assert conn.execute(text("SELECT 1")).scalar_one() == 1
    finally:
        engine.dispose()


# --- the worker pool ------------------------------------------------------------------------


def test_the_worker_pool_is_configurable(env: pytest.MonkeyPatch) -> None:
    env.setenv("WORKER_DB_POOL_SIZE", "3")
    env.setenv("WORKER_DB_POOL_MAX_OVERFLOW", "0")
    env.setenv("WORKER_DB_POOL_TIMEOUT_SECS", "2.5")
    assert DatabaseSettings().worker_pool_options() == {"pool_size": 3, "max_overflow": 0, "pool_timeout": 2.5}
    env.setenv("WORKER_DB_POOL_SIZE", "0")
    with pytest.raises(ConfigurationError, match="WORKER_DB_POOL_SIZE"):
        DatabaseSettings()


def test_the_sync_engine_uses_the_worker_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo_speech.store import engine as store_engine

    monkeypatch.setenv("WORKER_DB_POOL_SIZE", "3")
    monkeypatch.setenv("WORKER_DB_POOL_MAX_OVERFLOW", "1")
    monkeypatch.setattr(store_engine, "_sync", None)
    try:
        pool = store_engine.sync_engine().pool
        assert (pool.size(), pool._max_overflow) == (3, 1)  # ty: ignore[missing-attribute]
    finally:
        store_engine.dispose_sync()


# --- the migration path ---------------------------------------------------------------------


def test_migrations_run_over_the_migration_url(db, monkeypatch: pytest.MonkeyPatch) -> None:
    """``make_migration_engine`` connects to MIGRATION_DATABASE_URL, not DATABASE_URL."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://db.invalid:1/speech")
    monkeypatch.setenv("MIGRATION_DATABASE_URL", TEST_DIRECT_DATABASE_URL)
    from specivo_speech.store import migrate

    engine = make_migration_engine()
    try:
        assert engine.url.host != "db.invalid"
        assert migrate.current_revision(engine) == migrate.head_revision()
    finally:
        engine.dispose()
    assert migrate.current_revision() == migrate.head_revision()  # the default engine too


def test_a_transaction_pooler_without_a_migration_url_warns(monkeypatch, caplog) -> None:
    from specivo_speech.store import migrate

    monkeypatch.setenv("DATABASE_POOLER", "transaction")
    monkeypatch.delenv("MIGRATION_DATABASE_URL", raising=False)
    monkeypatch.delenv("QUEUE_LISTEN", raising=False)
    with caplog.at_level("WARNING", logger="migrate"):
        migrate._warn_migrating_through_a_transaction_pooler(None)
    assert "MIGRATION_DATABASE_URL" in caplog.text
    caplog.clear()
    monkeypatch.setenv("MIGRATION_DATABASE_URL", TEST_DIRECT_DATABASE_URL)
    with caplog.at_level("WARNING", logger="migrate"):
        migrate._warn_migrating_through_a_transaction_pooler(None)
    assert caplog.text == ""


# --- TLS to the test database (it runs with ssl=on and the snake-oil certificate) -------------

_tls = pytest.mark.skipif(bool(TEST_POOLER), reason="TLS is tested on the direct test database")


@_tls
def test_sslmode_require_connects_with_tls(db) -> None:
    from specivo_speech.doctor.database import ssl_in_use

    engine = make_sync_engine(database_settings(DATABASE_URL=_with(TEST_DIRECT_DATABASE_URL, "sslmode=require")))
    try:
        with guard.unguarded(), engine.connect() as conn:
            assert ssl_in_use(conn) is True
            assert conn.execute(text("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")).scalar_one()
    finally:
        engine.dispose()


@_tls
def test_verify_full_without_the_ca_fails_with_a_clear_error(db, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))  # no ~/.postgresql/root.crt
    missing = tmp_path / "no-ca.pem"
    url = _with(TEST_DIRECT_DATABASE_URL, f"sslmode=verify-full&sslrootcert={missing}")
    engine = make_sync_engine(database_settings(DATABASE_URL=url), poolclass=NullPool)
    try:
        with pytest.raises(OperationalError, match="root certificate file"), guard.unguarded(), engine.connect():
            pass
    finally:
        engine.dispose()


def _with(url: str, query: str) -> str:
    return url + ("&" if "?" in url else "?") + query


def test_the_test_run_names_its_database() -> None:
    assert os.environ["DATABASE_URL"].startswith("postgresql://")

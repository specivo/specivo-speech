"""Database settings (part of ``core.settings``): where the database is, who connects, what
sits in between, and the connection pools.

Where: ``DATABASE_URL``, ``postgresql://host[:port]/dbname[?libpq parameters]``
(``postgres://`` and ``postgresql+psycopg://`` are accepted too). The query parameters go to
libpq unchanged (``sslmode``, ``sslrootcert``, ``sslcert``, ``sslkey``,
``target_session_attrs``, ``options``, ...). A URL never holds credentials: user and
password in it are refused, so a URL that ends up in a log line gives nothing away. The
single-user local profile sets a ``sqlite:////path`` URL for itself (``accept_sqlite``);
every other process refuses one.
``MIGRATION_DATABASE_URL`` (optional, same rules) is where schema changes and grants run:
``migrate``, ``MIGRATE_ON_START``, ``roles`` and the grants after a migration. Normally a
direct connection that bypasses a pooler; unset, ``DATABASE_URL``.

Who: ``DATABASE_USER`` (unset: libpq's default, ``PGUSER`` or the account's name) and
``DATABASE_PASSWORD``, or ``DATABASE_PASSWORD_FILE``: a file holding it, read again for every
new connection (a sidecar may rewrite it with a fresh token), which wins over
``DATABASE_PASSWORD``. The file must not be readable by others, nor writable by anyone but
its owner.

In between: ``DATABASE_POOLER`` (``none``, ``session``, ``transaction``) says what sits in
front of PostgreSQL. Behind a transaction pooler the workers do not LISTEN for new jobs
(they poll every ``QUEUE_POLL_SECS``; ``QUEUE_LISTEN=true`` is then refused).

Pools: each process keeps a pool of connections: ``*_DB_POOL_SIZE`` stay open, up to
``*_DB_POOL_MAX_OVERFLOW`` more are opened under load and closed when returned, and a
request that finds none free within ``*_DB_POOL_TIMEOUT_SECS`` answers 503 ``busy`` with
``Retry-After`` (API, realtime) or raises (``WORKER_DB_POOL_*``: the synchronous engine of
the daemons, the housekeeper and the commands). The realtime worker's pool is small (key
lookups and usage records only) and its wait short, well inside a recognize request's
deadline.

Every connection counts against the database's ``max_connections`` (or the pooler's
``max_client_conn``): the sum over the processes of size plus overflow must stay below it.
"""

from __future__ import annotations

import ipaddress
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import SplitResult, parse_qsl, unquote, urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator

from specivo_speech.core.settings_base import COMMON_CONFIG, ConfigurationError, SettingsBase

if TYPE_CHECKING:
    from sqlalchemy import URL

# The bounds of every pool setting: enough for a large host, small enough to catch a typo.
MAX_POOL_SIZE = 200
MAX_POOL_OVERFLOW = 400
MAX_POOL_TIMEOUT_SECS = 120.0

# The development database password of the compose files and the tests. Refused, like
# an empty password, outside ENVIRONMENT=development.
DEV_DATABASE_PASSWORD = "devpassword"

# The URL schemes the server processes accept, and the SQLAlchemy driver each one means.
# One driver, psycopg 3, for the sync and the async engine.
SCHEMES = {
    "postgresql": "postgresql+psycopg",
    "postgres": "postgresql+psycopg",
    "postgresql+psycopg": "postgresql+psycopg",
}
# The scheme of the single-user local profile's database file: accepted only in the process
# that runs that profile (``accept_sqlite``). The server processes need PostgreSQL.
SQLITE_SCHEME = "sqlite"
_sqlite_accepted = False
# Query parameters that would put a credential (or a file or service entry that holds one)
# into the URL.
_CREDENTIAL_PARAMS = frozenset({"user", "password", "sslpassword", "passfile", "service"})
# libpq's parameter names: lower-case letters and underscores. Anything else (a space, an
# escape) is refused rather than guessed at: libpq and this check must read the same key.
_PARAM_NAME = re.compile(r"[a-z_]+")

Pooler = Literal["none", "session", "transaction"]


def pool_options(size: int, max_overflow: int, timeout_secs: float) -> dict[str, Any]:
    """The keyword arguments of ``store.engine.make_*_engine`` for a pool."""
    return {"pool_size": size, "max_overflow": max_overflow, "pool_timeout": timeout_secs}


def accept_sqlite(accepted: bool = True) -> None:
    """Let this process use ``sqlite:///`` URLs: the local profile calls it before any
    settings are read. Not a setting on purpose, so no server process can be pointed at a
    SQLite file."""
    global _sqlite_accepted
    _sqlite_accepted = accepted


@dataclass(frozen=True)
class DatabaseAddress:
    """Where a database is: what ``DATABASE_URL`` (or ``MIGRATION_DATABASE_URL``) says."""

    driver: str
    host: str | None
    port: int | None
    database: str
    query: tuple[tuple[str, str], ...] = ()

    @property
    def is_sqlite(self) -> bool:
        return self.driver.startswith(SQLITE_SCHEME)

    def param(self, name: str) -> str | None:
        """The last value of query parameter ``name`` (libpq's rule), or None."""
        values = [value for key, value in self.query if key == name]
        return values[-1] if values else None

    def hosts(self) -> list[str | None]:
        """The hosts libpq really connects to: the ``host`` and ``hostaddr`` parameters (each
        a comma list) when the URL has them, else the URL's host (None: libpq's default, a
        Unix socket)."""
        listed = [self.param(name) for name in ("host", "hostaddr")]
        hosts = [entry.strip() or None for value in listed if value is not None for entry in value.split(",")]
        return hosts or [self.host]

    def is_local(self) -> bool:
        """Every host it connects to is this machine (a Unix socket or loopback) or a
        service of the bundled compose stack."""
        return all(is_local_host(host) for host in self.hosts())

    def url(self, username: str | None, password: str | None) -> URL:
        """The SQLAlchemy URL (``str()`` and ``repr()`` mask the password)."""
        from sqlalchemy import URL  # every extra that connects installs SQLAlchemy

        if self.is_sqlite:
            return URL.create(self.driver, database=self.database)
        query: dict[str, str | tuple[str, ...]] = {}
        for key, value in self.query:
            query[key] = value  # the last one wins, as in libpq
        return URL.create(
            self.driver,
            username=username or None,
            password=password or None,
            host=self.host,
            port=self.port,
            database=self.database,
            query=query,
        )


def parse_database_url(value: str, variable: str = "DATABASE_URL") -> DatabaseAddress:
    """Parse a database URL; ``ValueError`` naming ``variable`` when it is not one the
    server processes accept."""
    parts = urlsplit(value.strip())
    scheme = parts.scheme.lower()
    if scheme == SQLITE_SCHEME and _sqlite_accepted:
        return _sqlite_address(parts, variable)
    driver = SCHEMES.get(scheme)
    if driver is None:
        shown = scheme or "none"
        raise ValueError(
            f"{variable}: the scheme {shown!r} is not supported; the server processes need PostgreSQL "
            "(postgresql://host:port/dbname). SQLite is only for the single-user local profile"
        )
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError(
            f"{variable} must not hold credentials: set DATABASE_USER and DATABASE_PASSWORD "
            "(or DATABASE_PASSWORD_FILE) instead"
        )
    query = tuple(parse_qsl(parts.query, keep_blank_values=True))
    for key, _ in query:
        if not _PARAM_NAME.fullmatch(key):
            raise ValueError(f"{variable}: {key!r} is not a libpq parameter name (lower-case letters and _ only)")
    if {key for key, _ in query} & _CREDENTIAL_PARAMS:
        raise ValueError(
            f"{variable} must not hold credentials (user, password, sslpassword, passfile or service in the "
            "query): use DATABASE_USER and DATABASE_PASSWORD"
        )
    if parts.fragment:
        raise ValueError(f"{variable}: a URL fragment ('#...') is not allowed")
    try:
        port = parts.port
    except ValueError:
        raise ValueError(f"{variable}: the port is not a number between 0 and 65535") from None
    path = parts.path.removeprefix("/")
    if not path or "/" in path:
        raise ValueError(f"{variable}: name one database after the host, e.g. postgresql://db.example.test/speech")
    host = unquote(parts.hostname) if parts.hostname else None
    return DatabaseAddress(driver, host, port, unquote(path), query)


def _sqlite_address(parts: SplitResult, variable: str) -> DatabaseAddress:
    """``sqlite:////absolute/path``: a file on this machine, nothing else in the URL."""
    file = unquote(parts.path.removeprefix("/"))
    if parts.netloc or parts.query or parts.fragment or not file.startswith("/"):
        raise ValueError(f"{variable}: a SQLite database is sqlite:////absolute/path/to/file")
    return DatabaseAddress("sqlite+pysqlite", None, None, file)


# Hosts that are a service of the bundled compose stack: TLS is not needed there (the
# project's internal network).
BUNDLED_HOSTS = frozenset({"localhost", "postgres", "pgbouncer"})


def is_local_host(host: str | None) -> bool:
    """A Unix socket (None or a path), loopback, or a bundled service name."""
    if host is None or host.startswith("/") or host in BUNDLED_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def read_password_file(path: Path) -> str:
    """The password in ``path`` without its trailing line break. ``ConfigurationError``
    when the file cannot be read, others can read it, or anyone but its owner can write it."""
    try:
        mode = path.stat().st_mode
        if mode & (stat.S_IROTH | stat.S_IWGRP | stat.S_IWOTH):
            raise ConfigurationError(
                "DATABASE_PASSWORD_FILE must not be readable by others or writable by anyone but its owner "
                f"(mode {stat.S_IMODE(mode):04o}; e.g. chmod 0400, or 0440 for a group)"
            )
        return path.read_text().rstrip("\r\n")
    except OSError as exc:
        raise ConfigurationError(f"DATABASE_PASSWORD_FILE cannot be read: {exc.strerror}") from None


class PoolerSettings(SettingsBase):
    """``DATABASE_POOLER``: what sits in front of PostgreSQL (shared by ``DatabaseSettings``
    and ``QueueSettings``, whose wake-up mode follows it)."""

    model_config = COMMON_CONFIG

    database_pooler: Pooler = Field(default="none", alias="DATABASE_POOLER")


class WorkerPoolSettings(SettingsBase):
    """The synchronous engine's pool: the batch daemon, the media worker, the housekeeper and
    the commands (the migrations use no pool)."""

    model_config = COMMON_CONFIG

    worker_db_pool_size: int = Field(default=2, ge=1, le=MAX_POOL_SIZE, alias="WORKER_DB_POOL_SIZE")
    worker_db_pool_max_overflow: int = Field(default=4, ge=0, le=MAX_POOL_OVERFLOW, alias="WORKER_DB_POOL_MAX_OVERFLOW")
    worker_db_pool_timeout_secs: float = Field(
        default=10.0, gt=0, le=MAX_POOL_TIMEOUT_SECS, alias="WORKER_DB_POOL_TIMEOUT_SECS"
    )

    def worker_pool_options(self) -> dict[str, Any]:
        return pool_options(
            self.worker_db_pool_size, self.worker_db_pool_max_overflow, self.worker_db_pool_timeout_secs
        )


class DatabaseSettings(WorkerPoolSettings, PoolerSettings):
    """The connection: ``DATABASE_*``, ``MIGRATION_DATABASE_URL`` and ``ENVIRONMENT``."""

    model_config = COMMON_CONFIG

    # "development" allows the development database password; anything else refuses it.
    environment: str = Field(default="production", alias="ENVIRONMENT")
    # Not in repr(): no settings object shows a connection string (or a host name).
    database_url_value: str | None = Field(default=None, alias="DATABASE_URL", repr=False)
    migration_database_url_value: str | None = Field(default=None, alias="MIGRATION_DATABASE_URL", repr=False)
    database_user: str | None = Field(default=None, alias="DATABASE_USER")
    database_password: SecretStr = Field(default=SecretStr(""), alias="DATABASE_PASSWORD")
    database_password_file: Path | None = Field(default=None, alias="DATABASE_PASSWORD_FILE")
    # libpq's own TLS defaults (used when the URL does not set the parameter): read only so
    # that doctor judges the TLS the connection really gets.
    pgsslmode: str | None = Field(default=None, alias="PGSSLMODE")
    pgsslrootcert: str | None = Field(default=None, alias="PGSSLROOTCERT")
    pgsslkey: str | None = Field(default=None, alias="PGSSLKEY")

    @field_validator("database_url_value")
    @classmethod
    def _valid_url(cls, value: str | None) -> str | None:
        if value is not None:
            parse_database_url(value, "DATABASE_URL")
        return value

    @field_validator("migration_database_url_value")
    @classmethod
    def _valid_migration_url(cls, value: str | None) -> str | None:
        if value is not None:
            parse_database_url(value, "MIGRATION_DATABASE_URL")
        return value

    @model_validator(mode="after")
    def _user_is_a_name(self) -> DatabaseSettings:
        if self.database_user is not None and not self.database_user.strip():
            raise ValueError("DATABASE_USER: a role name")
        return self

    def tls_defaults(self) -> dict[str, str]:
        """libpq's TLS parameters from its environment (PGSSLMODE, PGSSLROOTCERT, PGSSLKEY):
        they apply where DATABASE_URL does not set the parameter."""
        values = {"sslmode": self.pgsslmode, "sslrootcert": self.pgsslrootcert, "sslkey": self.pgsslkey}
        return {key: value for key, value in values.items() if value}

    def address(self) -> DatabaseAddress:
        """Where the database is (``DATABASE_URL``); ``ConfigurationError`` when unset."""
        if self.database_url_value is None:
            raise ConfigurationError(
                "DATABASE_URL is not set: postgresql://host:port/dbname (credentials go in "
                "DATABASE_USER and DATABASE_PASSWORD)"
            )
        return parse_database_url(self.database_url_value, "DATABASE_URL")

    def migration_address(self) -> DatabaseAddress:
        """Where schema changes run: ``MIGRATION_DATABASE_URL``, else ``DATABASE_URL``."""
        if self.migration_database_url_value is None:
            return self.address()
        return parse_database_url(self.migration_database_url_value, "MIGRATION_DATABASE_URL")

    @property
    def has_migration_url(self) -> bool:
        return self.migration_database_url_value is not None

    def password(self) -> str:
        """This process's password: the file's content when ``DATABASE_PASSWORD_FILE`` is set
        (read now), else ``DATABASE_PASSWORD``."""
        if self.database_password_file is not None:
            return read_password_file(self.database_password_file)
        return self.database_password.get_secret_value()

    @property
    def database_url(self) -> URL:
        """SQLAlchemy URL of every process (psycopg 3 driver).

        One URL for both sides: ``create_engine`` uses psycopg synchronously (daemon,
        commands, migrations), ``create_async_engine`` asynchronously (API, realtime).
        Built from its parts, so any character in the user name or password is safe.
        ``str()`` and ``repr()`` of the URL mask the password. With
        ``DATABASE_PASSWORD_FILE`` the URL holds no password: the engine reads the file for
        every new connection (``store.engine``).
        """
        return self.address().url(self.database_user, self._url_password())

    @property
    def migration_url(self) -> URL:
        """The URL of ``migration_address()``, with this process's credentials."""
        return self.migration_address().url(self.database_user, self._url_password())

    def _url_password(self) -> str | None:
        if self.database_password_file is not None:
            return None
        return self.database_password.get_secret_value() or None

    def require_database_password(self) -> None:
        """Refuse to start without ``DATABASE_URL``, or without a real password outside
        development (``DATABASE_PASSWORD`` or ``DATABASE_PASSWORD_FILE``).

        Every server process and command that connects calls this first.
        """
        address = self.address()
        self.migration_address()
        if address.is_sqlite:
            return  # a file of this user: its permissions are the protection
        password = self.password()
        if self.environment == "development":
            return
        if password in ("", DEV_DATABASE_PASSWORD):
            source = "DATABASE_PASSWORD_FILE" if self.database_password_file is not None else "DATABASE_PASSWORD"
            raise ConfigurationError(
                f"{source}: the database password is unset, empty or the development default "
                f"'{DEV_DATABASE_PASSWORD}'. Set a real password, or ENVIRONMENT=development "
                "for a local development setup."
            )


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

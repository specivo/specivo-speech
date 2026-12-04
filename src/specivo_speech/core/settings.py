"""Typed settings for every process: API, realtime worker, batch daemon and the CLI.

This is the only module of the package that reads the environment. Variable names and
defaults are the ones the processes used before they shared this module.

- ``Settings``: the API (and the database and keys the realtime worker shares with it).
  Cached by ``get_settings()``.
- ``RealtimeSettings``: the realtime recognize worker. Cached by
  ``get_realtime_settings()``.
- ``DaemonSettings``: the batch daemon. Not cached: ``load_daemon_settings()`` reads the
  environment on every call, as the daemon always did (an operator restarting with a new
  environment, or a test changing a variable, sees the current value).
- ``EngineSettings``: what the engines read when they load a model.
- ``DatabaseSettings``: the connection alone, for the migration and key commands.
- ``JobSettings``: model defaults and retries of jobs (API and daemon).
- ``QueueSettings``: leases, sweeps, retries, pools, shutdown and wake-ups (daemon).
- ``DataDirSettings``: the upload and transcript directories (API and daemon).
- ``ProxySettings``: reverse-proxy options of both HTTP servers (API and realtime).

Rules shared by every class:

- Variables are found by their documented names only (``POSTGRES_PORT``,
  ``REALTIME_PORT``, ...), never by the Python field name (``port``, ``host``).
- An empty variable counts as unset: the default applies.
- Outside ``ENVIRONMENT=development`` a process refuses to start without a real
  database password (``DatabaseSettings.require_database_password``).
- Secrets (``POSTGRES_PASSWORD``, ``HF_TOKEN``) are ``SecretStr``: ``repr()`` and
  ``str()`` of a settings object never show them, and no field shows a connection
  string. Code that needs the value calls ``get_secret_value()``.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BeforeValidator, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from sqlalchemy import URL

# The development database password of the compose files and the tests. Refused, like
# an empty password, outside ENVIRONMENT=development.
DEV_DATABASE_PASSWORD = "devpassword"

# GigaAM's short form takes up to about 25 s per call; one recognition window never goes
# beyond it. Longer audio is cut at pauses into windows (realtime.windowing).
ENGINE_MAX_SECONDS = 25.0
# Upper bound for RECOGNIZE_MAX_SECONDS: the recognize path is for phrases, not files.
RECOGNIZE_HARD_MAX_SECONDS = 60.0

_FALSE = ("0", "false", "no", "off")


def _env_flag(value: Any) -> Any:
    """The daemon's flag rule: anything but 0/false/no/off (any case) is true."""
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE
    return value


# A boolean read with the daemon's lenient rule (see ``_env_flag``).
EnvFlag = Annotated[bool, BeforeValidator(_env_flag)]

_COMMON = SettingsConfigDict(
    env_file=".env",
    env_file_encoding="utf-8",
    extra="ignore",
    env_ignore_empty=True,
)


class ConfigurationError(RuntimeError):
    """A setting makes it unsafe or impossible to start the process."""


class DatabaseSettings(BaseSettings):
    """PostgreSQL connection from POSTGRES_*, and ENVIRONMENT."""

    model_config = _COMMON

    # "development" allows the development database password; anything else refuses it.
    environment: str = Field(default="production", alias="ENVIRONMENT")
    postgres_user: str = Field(default="transcribe", alias="POSTGRES_USER")
    postgres_password: SecretStr = Field(default=SecretStr(""), alias="POSTGRES_PASSWORD")
    postgres_db: str = Field(default="transcribe", alias="POSTGRES_DB")
    postgres_host: str = Field(default="localhost", alias="POSTGRES_HOST")
    postgres_port: int = Field(default=5432, alias="POSTGRES_PORT")

    @property
    def database_url(self) -> URL:
        """SQLAlchemy URL of every process (psycopg 3 driver).

        One URL for both sides: ``create_engine`` uses psycopg synchronously (daemon,
        commands, migrations), ``create_async_engine`` asynchronously (API, realtime).
        Built from its parts, so any character in the user name or password is safe.
        ``str()`` and ``repr()`` of the URL mask the password.
        """
        from sqlalchemy import URL  # every extra that connects installs SQLAlchemy

        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )

    def require_database_password(self) -> None:
        """Refuse to start without a real POSTGRES_PASSWORD outside development.

        Every server process and command that connects calls this first.
        """
        if self.environment == "development":
            return
        if self.postgres_password.get_secret_value() in ("", DEV_DATABASE_PASSWORD):
            raise ConfigurationError(
                "POSTGRES_PASSWORD is unset, empty or the development default "
                f"'{DEV_DATABASE_PASSWORD}'. Set a real password, or ENVIRONMENT=development "
                "for a local development setup."
            )


class DataDirSettings(BaseSettings):
    """Where uploads and transcripts live: the API writes uploads, the daemon both."""

    model_config = _COMMON

    uploads_dir: str = Field(default="/data/uploads", alias="UPLOADS_DIR")
    transcripts_dir: str = Field(default="/data/transcripts", alias="TRANSCRIPTS_DIR")


class ProxySettings(BaseSettings):
    """Running behind a reverse proxy: shared by both HTTP servers (API and realtime).

    ``specivo-speech api`` and ``specivo-speech realtime`` pass these to uvicorn; the
    flags --root-path, --[no-]proxy-headers and --forwarded-allow-ips override them.
    The defaults are uvicorn's own.
    """

    model_config = _COMMON

    # The path prefix the proxy serves the server under, e.g. /speech; empty: the root.
    root_path: str = Field(default="", alias="ROOT_PATH")
    # Trust X-Forwarded-For / X-Forwarded-Proto from the addresses below.
    proxy_headers: bool = Field(default=True, alias="PROXY_HEADERS")
    # Comma-separated addresses or networks whose forwarded headers are trusted; "*"
    # trusts every client (only when nothing but the proxy can reach the server).
    forwarded_allow_ips: str = Field(default="127.0.0.1", alias="FORWARDED_ALLOW_IPS")

    def uvicorn_proxy_options(
        self,
        root_path: str | None = None,
        proxy_headers: bool | None = None,
        forwarded_allow_ips: str | None = None,
    ) -> dict[str, Any]:
        """``uvicorn.run`` keyword arguments: each value given wins over its setting."""
        return {
            "root_path": self.root_path if root_path is None else root_path,
            "proxy_headers": self.proxy_headers if proxy_headers is None else proxy_headers,
            "forwarded_allow_ips": self.forwarded_allow_ips if forwarded_allow_ips is None else forwarded_allow_ips,
        }


class JobSettings(BaseSettings):
    """How transcription jobs are made and retried: read by the API (at submit) and the daemon."""

    model_config = _COMMON

    # Unset: the registry's default model.
    default_model: str | None = Field(default=None, alias="DEFAULT_MODEL")
    # Comma-separated model ids offered by GET /models; empty: every model.
    enabled_models: str = Field(default="", alias="ENABLED_MODELS")
    # Automatic retries of a failed or interrupted job: it gets 1 + MAX_FILE_RETRIES attempts.
    max_file_retries: int = Field(default=2, ge=0, alias="MAX_FILE_RETRIES")

    def enabled_model_ids(self) -> list[str] | None:
        """The ENABLED_MODELS list, or None for every model."""
        ids = [x.strip() for x in self.enabled_models.split(",") if x.strip()]
        return ids or None


class Settings(ProxySettings, DataDirSettings, JobSettings, DatabaseSettings):
    """The API process."""

    model_config = _COMMON

    max_upload_bytes: int = Field(default=2 * 1024 * 1024 * 1024, alias="MAX_UPLOAD_BYTES")  # 2 GB
    # Apply pending schema migrations at start (store.migrate). Turn off when a
    # deployment runs `specivo-speech migrate` as a separate step: the process then
    # refuses to start while the database is not at the current schema.
    migrate_on_start: bool = Field(default=True, alias="MIGRATE_ON_START")


@lru_cache
def get_settings() -> Settings:
    return Settings()


class RealtimeSettings(ProxySettings):
    """The realtime recognize worker (database and keys: ``Settings``)."""

    model_config = _COMMON

    host: str = Field(default="0.0.0.0", alias="REALTIME_HOST")
    port: int = Field(default=8000, alias="REALTIME_PORT")
    model: str = Field(default="gigaam-v4-ctc", alias="REALTIME_MODEL")
    device: str = Field(default="cpu", alias="DEVICE")
    max_seconds: float = Field(default=45.0, alias="RECOGNIZE_MAX_SECONDS")
    # Audio up to this long is one model call; longer audio is cut at pauses into windows
    # of at most this length.
    window_secs: float = Field(default=22.0, alias="RECOGNIZE_WINDOW_SECONDS")
    max_bytes: int = Field(default=2 * 1024 * 1024, alias="RECOGNIZE_MAX_BYTES")
    max_waiting: int = Field(default=2, alias="RECOGNIZE_MAX_WAITING")
    wait_secs: float = Field(default=2.0, alias="RECOGNIZE_WAIT_SECONDS")
    deadline_secs: float = Field(default=8.0, alias="RECOGNIZE_DEADLINE_SECONDS")
    # Deadline for audio longer than one window (recognised in several model calls).
    # Measured on a 2-CPU container: 40 s took 2.8-4.6 s against 0.5 s for a 5 s phrase.
    long_deadline_secs: float = Field(default=20.0, alias="RECOGNIZE_LONG_DEADLINE_SECONDS")
    # Below this level the audio counts as silence and the model is not run.
    silence_dbfs: float = Field(default=-55.0, alias="RECOGNIZE_SILENCE_DBFS")
    # After this many seconds without a recognition run a short throw-away one, so the
    # host does not reclaim the model's idle memory (0 = off). See RecognizeService.keep_warm.
    keepwarm_secs: float = Field(default=60.0, ge=0, alias="RECOGNIZE_KEEPWARM_SECS")

    @field_validator("max_seconds")
    @classmethod
    def _within_engine_limit(cls, v: float) -> float:
        if not 0 < v <= RECOGNIZE_HARD_MAX_SECONDS:
            raise ValueError(f"RECOGNIZE_MAX_SECONDS must be in (0, {RECOGNIZE_HARD_MAX_SECONDS:g}]")
        return v

    @field_validator("window_secs")
    @classmethod
    def _window_within_engine_limit(cls, v: float) -> float:
        if not 8.0 <= v <= ENGINE_MAX_SECONDS:
            raise ValueError(f"RECOGNIZE_WINDOW_SECONDS must be in [8, {ENGINE_MAX_SECONDS:g}]")
        return v


@lru_cache
def get_realtime_settings() -> RealtimeSettings:
    return RealtimeSettings()


class EngineSettings(BaseSettings):
    """Read by the engines when they load a model (batch daemon and realtime worker)."""

    model_config = _COMMON

    hf_token: SecretStr | None = Field(default=None, alias="HF_TOKEN")
    whisper_threads: int = Field(default=8, alias="WHISPER_THREADS")
    # Unset: the engine's own default.
    torch_num_threads: int | None = Field(default=None, alias="TORCH_NUM_THREADS")
    gigaam_batch_size: int | None = Field(default=None, alias="GIGAAM_BATCH_SIZE")

    def hf_token_value(self) -> str | None:
        """The Hugging Face token itself, for the library call that needs it."""
        return self.hf_token.get_secret_value() if self.hf_token is not None else None


def load_engine_settings() -> EngineSettings:
    """Fresh from the environment on every call."""
    return EngineSettings()


# A pool name: also part of the notification channel ``speech_jobs_<pool>``.
POOL_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,39}$"


class QueueSettings(BaseSettings):
    """The job queue as a worker sees it (see ``queue.config.QueueConfig``).

    A claimed job holds a lease of ``JOB_LEASE_SECS``, extended every
    ``JOB_HEARTBEAT_SECS``. A job whose lease ran out (its worker died) goes back to the
    queue on the next sweep (every ``JOB_SWEEP_SECS``) and counts a lease loss; after
    ``MAX_LEASE_LOSSES`` it fails. A transient failure waits a backoff with jitter. On
    SIGTERM a worker hands its job back within ``WORKER_SHUTDOWN_GRACE_SECS`` (plus
    ``WORKER_FINISH_GRACE_SECS`` for a job already storing its result).
    """

    model_config = _COMMON

    worker_pools: str = Field(default="inference", alias="WORKER_POOLS")
    job_lease_secs: float = Field(default=90.0, ge=1, alias="JOB_LEASE_SECS")
    job_heartbeat_secs: float = Field(default=30.0, gt=0, alias="JOB_HEARTBEAT_SECS")
    job_sweep_secs: float = Field(default=15.0, gt=0, alias="JOB_SWEEP_SECS")
    max_lease_losses: int = Field(default=3, ge=1, alias="MAX_LEASE_LOSSES")
    retry_backoff_secs: float = Field(default=60.0, ge=0, alias="RETRY_BACKOFF_SECS")
    retry_backoff_max_secs: float = Field(default=1800.0, ge=0, alias="RETRY_BACKOFF_MAX_SECS")
    retry_backoff_jitter: float = Field(default=0.2, ge=0, le=1, alias="RETRY_BACKOFF_JITTER")
    worker_shutdown_grace_secs: float = Field(default=30.0, ge=0, alias="WORKER_SHUTDOWN_GRACE_SECS")
    # Extra time at shutdown for a job that is already storing its result.
    worker_finish_grace_secs: float = Field(default=10.0, ge=0, alias="WORKER_FINISH_GRACE_SECS")
    # Rows of stopped (or silent) workers are deleted after this many days.
    worker_rows_keep_days: float = Field(default=7.0, gt=0, alias="WORKER_ROWS_KEEP_DAYS")
    # LISTEN for new jobs on a dedicated connection; off behind a transaction pooler.
    queue_listen: EnvFlag = Field(default=True, alias="QUEUE_LISTEN")
    queue_poll_secs: float = Field(default=5.0, gt=0, alias="QUEUE_POLL_SECS")

    @field_validator("worker_pools")
    @classmethod
    def _valid_pools(cls, v: str) -> str:
        names = [name.strip() for name in v.split(",") if name.strip()]
        if not names or any(re.fullmatch(POOL_NAME_PATTERN, name) is None for name in names):
            raise ValueError("WORKER_POOLS: one or more comma-separated pool names (a-z, 0-9, _)")
        return ",".join(dict.fromkeys(names))

    @model_validator(mode="after")
    def _heartbeat_within_lease(self) -> QueueSettings:
        if self.job_heartbeat_secs * 2 > self.job_lease_secs:
            raise ValueError("JOB_HEARTBEAT_SECS must be at most half of JOB_LEASE_SECS")
        return self

    def pools(self) -> tuple[str, ...]:
        return tuple(self.worker_pools.split(","))


class DaemonSettings(QueueSettings, EngineSettings, DataDirSettings, JobSettings, DatabaseSettings):
    """The batch daemon."""

    model_config = _COMMON

    device: str = Field(default="cuda", alias="DEVICE")
    compute_type: str = Field(default="float16", alias="COMPUTE_TYPE")
    diarize_device: str | None = Field(default=None, alias="DIARIZE_DEVICE")
    # Load the default model at start (true) or with the first file (false).
    preload_model: EnvFlag = Field(default=True, alias="PRELOAD_MODEL")
    # Release the model after this many idle seconds; 0 keeps it loaded.
    model_idle_unload_secs: float = Field(default=0.0, alias="MODEL_IDLE_UNLOAD_SECS")
    migrate_on_start: EnvFlag = Field(default=True, alias="MIGRATE_ON_START")


def load_daemon_settings() -> DaemonSettings:
    """Fresh from the environment on every call (not cached, see the module docstring)."""
    return DaemonSettings()


def load_database_settings() -> DatabaseSettings:
    return DatabaseSettings()

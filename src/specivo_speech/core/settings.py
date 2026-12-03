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

Rules shared by every class:

- Variables are found by their documented names only (``POSTGRES_PORT``,
  ``REALTIME_PORT``, ...), never by the Python field name (``port``, ``host``).
- An empty variable counts as unset: the default applies.
- Outside ``ENVIRONMENT=development`` a process refuses to start without a real
  database password (``DatabaseSettings.require_database_password``).
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Any

from pydantic import BeforeValidator, Field, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The documented development key. Accepted only with ENVIRONMENT=development.
DEFAULT_API_KEY = "dev-api-key"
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

    # "development" allows the development defaults (database password, API key);
    # anything else refuses them.
    environment: str = Field(default="production", alias="ENVIRONMENT")
    postgres_user: str = Field(default="transcribe", alias="POSTGRES_USER")
    postgres_password: str = Field(default="", alias="POSTGRES_PASSWORD")
    postgres_db: str = Field(default="transcribe", alias="POSTGRES_DB")
    postgres_host: str = Field(default="localhost", alias="POSTGRES_HOST")
    postgres_port: int = Field(default=5432, alias="POSTGRES_PORT")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    def require_database_password(self) -> None:
        """Refuse to start without a real POSTGRES_PASSWORD outside development.

        Every server process and command that connects calls this first.
        """
        if self.environment == "development":
            return
        if self.postgres_password in ("", DEV_DATABASE_PASSWORD):
            raise ConfigurationError(
                "POSTGRES_PASSWORD is unset, empty or the development default "
                f"'{DEV_DATABASE_PASSWORD}'. Set a real password, or ENVIRONMENT=development "
                "for a local development setup."
            )

    @property
    def psycopg_dsn(self) -> str:
        """libpq connection string (migration runner, daemon, key commands)."""
        return (
            f"host={self.postgres_host} port={self.postgres_port} "
            f"user={self.postgres_user} password={self.postgres_password} "
            f"dbname={self.postgres_db}"
        )


class Settings(DatabaseSettings):
    """The API process."""

    model_config = _COMMON

    # Legacy shared key with every scope; real clients get keys from `specivo-speech keys`.
    # Unset or empty: no legacy key. DEFAULT_API_KEY is accepted only in development.
    api_key: str = Field(default="", alias="API_KEY")
    max_upload_bytes: int = Field(default=2 * 1024 * 1024 * 1024, alias="MAX_UPLOAD_BYTES")  # 2 GB
    web_ui_enabled: bool = Field(default=True, alias="WEB_UI_ENABLED")
    # Apply pending schema migrations at start (store.migrate). Turn off when a
    # deployment runs `specivo-speech migrate` as a separate step.
    migrate_on_start: bool = Field(default=True, alias="MIGRATE_ON_START")
    # Power the host off (POST /admin/shutdown, queue post_action shutdown*): right on a
    # rented GPU VM, wrong on a shared server. The daemon reads the same variable.
    machine_control_enabled: bool = Field(default=True, alias="MACHINE_CONTROL_ENABLED")

    # Read from UPLOAD_DIR, TRANSCRIPT_DIR and SAMPLES_DIR (field names). The daemon reads
    # UPLOADS_DIR and TRANSCRIPTS_DIR (see DaemonSettings).
    upload_dir: str = "/data/uploads"
    transcript_dir: str = "/data/transcripts"
    samples_dir: str = "/data/samples"


@lru_cache
def get_settings() -> Settings:
    return Settings()


class RealtimeSettings(BaseSettings):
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

    hf_token: str | None = Field(default=None, alias="HF_TOKEN")
    whisper_threads: int = Field(default=8, alias="WHISPER_THREADS")
    # Unset: the engine's own default.
    torch_num_threads: int | None = Field(default=None, alias="TORCH_NUM_THREADS")
    gigaam_batch_size: int | None = Field(default=None, alias="GIGAAM_BATCH_SIZE")


def load_engine_settings() -> EngineSettings:
    """Fresh from the environment on every call."""
    return EngineSettings()


class DaemonSettings(EngineSettings, DatabaseSettings):
    """The batch daemon."""

    model_config = _COMMON

    device: str = Field(default="cuda", alias="DEVICE")
    compute_type: str = Field(default="float16", alias="COMPUTE_TYPE")
    diarize_device: str | None = Field(default=None, alias="DIARIZE_DEVICE")
    uploads_dir: str = Field(default="/data/uploads", alias="UPLOADS_DIR")
    transcripts_dir: str = Field(default="/data/transcripts", alias="TRANSCRIPTS_DIR")
    samples_dir: str = Field(default="/data/samples", alias="SAMPLES_DIR")
    # Unset: the registry's default model.
    default_model: str | None = Field(default=None, alias="DEFAULT_MODEL")
    # Load the default model at start (true) or with the first file (false).
    preload_model: EnvFlag = Field(default=True, alias="PRELOAD_MODEL")
    # Release the model after this many idle seconds; 0 keeps it loaded.
    model_idle_unload_secs: float = Field(default=0.0, alias="MODEL_IDLE_UNLOAD_SECS")
    migrate_on_start: EnvFlag = Field(default=True, alias="MIGRATE_ON_START")
    machine_control_enabled: EnvFlag = Field(default=True, alias="MACHINE_CONTROL_ENABLED")
    # File claims and retries (see queue.claims.RecoveryConfig).
    claim_heartbeat_secs: int = Field(default=30, alias="CLAIM_HEARTBEAT_SECS")
    stale_claim_secs: int = Field(default=300, alias="STALE_CLAIM_SECS")
    max_file_retries: int = Field(default=2, alias="MAX_FILE_RETRIES")
    retry_backoff_secs: int = Field(default=60, alias="RETRY_BACKOFF_SECS")
    retry_backoff_max_secs: int = Field(default=3600, alias="RETRY_BACKOFF_MAX_SECS")


def load_daemon_settings() -> DaemonSettings:
    """Fresh from the environment on every call (not cached, see the module docstring)."""
    return DaemonSettings()


def load_database_settings() -> DatabaseSettings:
    return DatabaseSettings()

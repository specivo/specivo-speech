"""Typed settings for every process: API, realtime worker, batch daemon and the CLI.

This module (with its parts ``core.settings_limits``, ``core.settings_observability`` and
``core.settings_base``) is the only
place of the package that reads the environment. Variable names and
defaults are the ones the processes used before they shared this module.

- ``Settings``: the API (and the database and keys the realtime worker shares with it).
  Cached by ``get_settings()``.
- ``RealtimeSettings``: the realtime recognize worker. Cached by
  ``get_realtime_settings()``.
- ``DaemonSettings``: the batch daemon. Not cached: ``load_daemon_settings()`` reads the
  environment on every call, as the daemon always did (an operator restarting with a new
  environment, or a test changing a variable, sees the current value).
- ``EngineSettings``: what the engines read when they load a model, and where the models
  live (``MODELS_DIR``, ``MODELS_READ_ONLY``; see ``core.models_dir``).
- ``DatabaseSettings``: the connection alone, for the migration and key commands.
- ``JobSettings``: routing rules and retries of jobs (API and daemon).
- ``CatalogueSettings``: the model catalogue's deployment overlay (``MODELS_OVERLAY_DIR``).
- ``QueueSettings``: leases, sweeps, retries, pools, shutdown and wake-ups (daemon).
- ``MediaSettings``: what the media worker accepts, and the limits of ffmpeg and ffprobe.
- ``SandboxSettings``: ``MEDIA_SANDBOX`` (daemon and realtime worker).
- ``BlobSettings``: the blob store (local directory or S3) and its sweep (API and daemon).
- ``ProxySettings``: reverse-proxy options of both HTTP servers (API and realtime).
- ``WebhookSettings``: the secret key, the egress rules and webhook delivery (API and housekeeper).
- ``RetentionSettings``: retention defaults and caps (API, housekeeper, ``tenants set``).
- ``HousekeeperSettings``: the housekeeper process (sweeps, purges, webhook delivery).
- ``QuotaSettings`` and ``MediaBudgetSettings`` (in ``core.settings_limits``, part of this
  module): the tenant quotas' defaults, the queue ceiling, the failed-key throttle, and
  the time budget of a file judged by its size.
- ``ObservabilitySettings`` (in ``core.settings_observability``, part of every process's
  settings): log format and level, the metrics and probe server, OpenTelemetry. The
  OpenTelemetry exporter reads its own ``OTEL_EXPORTER_OTLP_*`` variables.

Rules shared by every class:

- Variables are found by their documented names only (``POSTGRES_PORT``,
  ``REALTIME_PORT``, ...), never by the Python field name (``port``, ``host``).
- An empty variable counts as unset: the default applies.
- A value that does not validate is a ``ConfigurationError`` naming the variables
  (``core.settings_base``); the command reports it with exit code 2.
- Outside ``ENVIRONMENT=development`` a process refuses to start without a real
  database password (``DatabaseSettings.require_database_password``).
- Secrets (``POSTGRES_PASSWORD``, ``HF_TOKEN``, the S3 keys, ``SPEECH_SECRET_KEY``) are ``SecretStr``: ``repr()`` and
  ``str()`` of a settings object never show them, and no field shows a connection
  string. Code that needs the value calls ``get_secret_value()``.
"""

from __future__ import annotations

import os
import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BeforeValidator, Field, SecretStr, field_validator, model_validator
from pydantic_settings import NoDecode

from specivo_speech.core.pools import DEFAULT_WORKER_POOLS
from specivo_speech.core.retention import KINDS, Limits
from specivo_speech.core.routing_rules import RoutingRule, parse_routing_rules
from specivo_speech.core.settings_base import COMMON_CONFIG, ConfigurationError, SettingsBase
from specivo_speech.core.settings_limits import (
    AudioQuotaSettings,
    MediaBudgetSettings,
    QuotaSettings,
    RunningLimitSettings,
)
from specivo_speech.core.settings_observability import ObservabilitySettings

if TYPE_CHECKING:
    from sqlalchemy import URL

# The development database password of the compose files and the tests. Refused, like
# an empty password, outside ENVIRONMENT=development.
DEV_DATABASE_PASSWORD = "devpassword"

# GigaAM's short form takes up to about 25 s per call; one recognition window never goes
# beyond it. Longer audio is cut at pauses into windows (pipeline.windowing).
ENGINE_MAX_SECONDS = 25.0
# Upper bound for RECOGNIZE_MAX_SECONDS: the recognize path is for phrases, not files.
RECOGNIZE_HARD_MAX_SECONDS = 60.0
# The most models one realtime worker pins (REALTIME_MODELS).
MAX_PINNED_MODELS = 8

_FALSE = ("0", "false", "no", "off")


def _env_flag(value: Any) -> Any:
    """The daemon's flag rule: anything but 0/false/no/off (any case) is true."""
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE
    return value


# A boolean read with the daemon's lenient rule (see ``_env_flag``).
EnvFlag = Annotated[bool, BeforeValidator(_env_flag)]

_COMMON = COMMON_CONFIG


class DatabaseSettings(SettingsBase):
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


class BlobSettings(SettingsBase):
    """Where blobs live (uploads, transcripts): the API and the daemon share one store.

    ``BLOB_STORE=local`` keeps them under ``BLOB_LOCAL_DIR`` (one host, or a volume all
    processes mount); ``s3`` in an S3-compatible bucket (required when workers run on
    several hosts). The orphan sweep runs in the housekeeper.
    """

    model_config = _COMMON

    blob_store: Literal["local", "s3"] = Field(default="local", alias="BLOB_STORE")
    blob_local_dir: str = Field(default="/data/blobs", alias="BLOB_LOCAL_DIR")
    # Local copies of blobs for tools that need a file (ffmpeg, the engines); empty: the
    # system's temporary directory.
    scratch_dir: str | None = Field(default=None, alias="SCRATCH_DIR")

    s3_bucket: str | None = Field(default=None, alias="S3_BUCKET")
    # Empty: AWS. Any S3-compatible server otherwise, e.g. https://s3.example.test.
    s3_endpoint_url: str | None = Field(default=None, alias="S3_ENDPOINT_URL")
    s3_region: str = Field(default="us-east-1", alias="S3_REGION")
    s3_addressing_style: Literal["path", "virtual"] = Field(default="path", alias="S3_ADDRESSING_STYLE")
    # Empty: boto3's own credential chain (environment, shared files, instance role).
    s3_access_key_id: SecretStr | None = Field(default=None, alias="S3_ACCESS_KEY_ID")
    s3_secret_access_key: SecretStr | None = Field(default=None, alias="S3_SECRET_ACCESS_KEY")
    # Put every key under this prefix (sharing a bucket), e.g. "speech/".
    s3_key_prefix: str = Field(default="", alias="S3_KEY_PREFIX")
    # Uploads longer than one part go up as a multipart upload of parts this size.
    s3_part_size_mb: int = Field(default=16, ge=5, le=512, alias="S3_PART_SIZE_MB")
    # A CA bundle file for an endpoint whose certificate a private authority signed.
    s3_ca_bundle: str | None = Field(default=None, alias="S3_CA_BUNDLE")

    # The orphan sweep (housekeeper; one at a time, in a thread of its own): every
    # BLOB_SWEEP_SECS (0: off), at most BLOB_SWEEP_BATCH blobs and rows and
    # BLOB_SWEEP_MAX_SECS per run. A blob without a row is deleted once it is older than
    # BLOB_ORPHAN_GRACE_SECS: keep that above the longest upload plus clock skew between
    # the hosts and the store (an S3 multipart object's time is when its upload began).
    blob_sweep_secs: float = Field(default=3600.0, ge=0, alias="BLOB_SWEEP_SECS")
    blob_orphan_grace_secs: float = Field(default=86400.0, ge=3600, alias="BLOB_ORPHAN_GRACE_SECS")
    blob_sweep_batch: int = Field(default=1000, ge=1, le=100_000, alias="BLOB_SWEEP_BATCH")
    blob_sweep_max_secs: float = Field(default=300.0, gt=0, alias="BLOB_SWEEP_MAX_SECS")

    @field_validator("s3_key_prefix")
    @classmethod
    def _prefix_shape(cls, v: str) -> str:
        if v and (v.startswith("/") or not v.endswith("/") or "//" in v or ".." in v.split("/")):
            raise ValueError("S3_KEY_PREFIX: empty, or segments ending with '/', e.g. 'speech/'")
        return v

    @model_validator(mode="after")
    def _s3_needs_a_bucket(self) -> BlobSettings:
        if self.blob_store == "s3" and not self.s3_bucket:
            raise ValueError("BLOB_STORE=s3 needs S3_BUCKET")
        if (self.s3_access_key_id is None) != (self.s3_secret_access_key is None):
            raise ValueError("set both S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY, or neither")
        return self

    def scratch_base(self) -> str:
        """Where the daemons keep their scratch directories (``<base>/<worker id>/``)."""
        if self.scratch_dir:
            return self.scratch_dir
        import os
        import tempfile

        return os.path.join(tempfile.gettempdir(), "specivo-speech-scratch")


class ProxySettings(SettingsBase):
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


class CatalogueSettings(SettingsBase):
    """The model catalogue: the built-in YAML plus a deployment overlay (API, workers, the
    ``models`` command; they must all see the same overlay)."""

    model_config = _COMMON

    # A directory of *.yaml files that add models or override fields of built-in ones
    # (registry.catalogue); unset: the built-in catalogue alone.
    models_overlay_dir: Path | None = Field(default=None, alias="MODELS_OVERLAY_DIR")


class JobSettings(CatalogueSettings):
    """How transcription jobs are made and retried: read by the API (at submit) and the daemon."""

    model_config = _COMMON

    # Ordered routing rules (YAML list of {language, tier, use}); empty: the built-in order.
    routing_rules: Annotated[tuple[RoutingRule, ...], BeforeValidator(parse_routing_rules), NoDecode] = Field(
        default=(), alias="ROUTING_RULES"
    )
    # Automatic retries of a failed or interrupted job: it gets 1 + MAX_FILE_RETRIES attempts.
    max_file_retries: int = Field(default=2, ge=0, alias="MAX_FILE_RETRIES")


# The retry schedule of a webhook delivery: seconds after each failed attempt (10 s,
# 1 min, 5 min, 30 min, 2 h, 6 h, 12 h; about 21 hours in all). Then it is `failed`.
DEFAULT_WEBHOOK_RETRY_SCHEDULE = "10,60,300,1800,7200,21600,43200"
# Shortest SPEECH_SECRET_KEY accepted (characters): `openssl rand -base64 32` gives 44.
SECRET_KEY_MIN_CHARS = 32


def _comma_list(value: Any) -> Any:
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    return value


class WebhookSettings(SettingsBase):
    """Webhooks (``webhooks``): secrets at rest, the egress rules, and delivery.

    The API reads the secret key (to seal a new endpoint's signing secret), the egress
    rules (to check a URL at registration) and the per-tenant limit; the housekeeper reads
    all of it (it delivers).
    """

    model_config = _COMMON

    # The key that seals secrets stored in the database (webhook signing secrets) with
    # AES-256-GCM. At least 32 characters; unset: webhook endpoints cannot be created
    # (503 `webhooks_unavailable`) and none is delivered.
    speech_secret_key: SecretStr | None = Field(default=None, alias="SPEECH_SECRET_KEY")
    # Earlier keys (comma-separated) still opened, so the key can be rotated: set the new
    # key, list the old one here, and secrets sealed with it keep working.
    speech_previous_secret_keys: SecretStr | None = Field(default=None, alias="SPEECH_PREVIOUS_SECRET_KEYS")
    # Networks a webhook may call although they are private, loopback or link-local
    # (comma-separated CIDRs, e.g. 10.20.0.0/16). Only a deployment can allow them.
    egress_allow_cidrs: Annotated[tuple[str, ...], BeforeValidator(_comma_list), NoDecode] = Field(
        default=(), alias="EGRESS_ALLOW_CIDRS"
    )
    # Plain http:// endpoints, for a receiver on this machine only (every address of the
    # host loopback, and loopback allowed in EGRESS_ALLOW_CIDRS). Local development.
    webhook_allow_http_loopback: EnvFlag = Field(default=False, alias="WEBHOOK_ALLOW_HTTP_LOOPBACK")
    webhook_max_endpoints_per_tenant: int = Field(default=20, ge=1, le=1000, alias="WEBHOOK_MAX_ENDPOINTS_PER_TENANT")
    # Housekeeper: deliver webhooks (the only process that does since 0.2.0).
    webhook_delivery_enabled: EnvFlag = Field(default=True, alias="WEBHOOK_DELIVERY_ENABLED")
    # One attempt: connect, send and the answer's status, all within this time.
    webhook_timeout_secs: float = Field(default=10.0, ge=1, le=60, alias="WEBHOOK_TIMEOUT_SECS")
    webhook_retry_schedule: Annotated[tuple[float, ...], BeforeValidator(_comma_list), NoDecode] = Field(
        default=tuple(float(s) for s in DEFAULT_WEBHOOK_RETRY_SCHEDULE.split(",")),
        alias="WEBHOOK_RETRY_SCHEDULE",
    )
    # Deliveries in flight per housekeeper, and per endpoint over every housekeeper.
    webhook_concurrency: int = Field(default=8, ge=1, le=64, alias="WEBHOOK_CONCURRENCY")
    webhook_max_in_flight_per_endpoint: int = Field(default=4, ge=1, le=64, alias="WEBHOOK_MAX_IN_FLIGHT_PER_ENDPOINT")
    # How often the housekeeping looks for new events and due deliveries.
    webhook_poll_secs: float = Field(default=2.0, gt=0, le=60, alias="WEBHOOK_POLL_SECS")
    # An endpoint with nothing but failures for this long is turned off (`failing`).
    webhook_disable_after_days: float = Field(default=3.0, gt=0, alias="WEBHOOK_DISABLE_AFTER_DAYS")
    # Delivery rows are deleted this long after they were made.
    webhook_deliveries_keep_days: float = Field(default=30.0, gt=0, alias="WEBHOOK_DELIVERIES_KEEP_DAYS")

    @field_validator("speech_secret_key")
    @classmethod
    def _long_key(cls, v: SecretStr | None) -> SecretStr | None:
        if v is not None and len(v.get_secret_value().strip()) < SECRET_KEY_MIN_CHARS:
            raise ValueError(f"SPEECH_SECRET_KEY must be at least {SECRET_KEY_MIN_CHARS} characters")
        return v

    @field_validator("egress_allow_cidrs")
    @classmethod
    def _networks(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        import ipaddress

        try:
            return tuple(str(ipaddress.ip_network(cidr, strict=False)) for cidr in v)
        except ValueError as exc:
            raise ValueError(f"EGRESS_ALLOW_CIDRS: {exc}") from exc

    @field_validator("webhook_retry_schedule")
    @classmethod
    def _schedule(cls, v: tuple[Any, ...]) -> tuple[float, ...]:
        delays = tuple(float(d) for d in v)
        if not delays or len(delays) > 20 or any(d < 0 or d > 7 * 86400 for d in delays):
            raise ValueError("WEBHOOK_RETRY_SCHEDULE: 1 to 20 comma-separated delays in seconds, each up to 7 days")
        return delays

    def secret_keys(self) -> tuple[str | None, tuple[str, ...]]:
        """The current secret key (None when unset) and the earlier ones."""
        current = self.speech_secret_key.get_secret_value().strip() if self.speech_secret_key else None
        previous = self.speech_previous_secret_keys.get_secret_value() if self.speech_previous_secret_keys else ""
        return current, tuple(k.strip() for k in previous.split(",") if k.strip())


def _days(name: str, default: int) -> Any:
    return Field(default=default, ge=0, le=36500, alias=name)


class RetentionSettings(SettingsBase):
    """Retention (``core.retention``): a default and a cap per kind; 0 = keep until
    deleted (a default of 0 needs a cap of 0; a cap of 0 is no cap). Added in 0.2.0."""

    model_config = _COMMON

    retention_source_hours: int = _days("RETENTION_SOURCE_HOURS", 24)
    retention_source_max_hours: int = _days("RETENTION_SOURCE_MAX_HOURS", 720)
    retention_output_days: int = _days("RETENTION_OUTPUT_DAYS", 7)
    retention_output_max_days: int = _days("RETENTION_OUTPUT_MAX_DAYS", 90)
    retention_transcript_days: int = _days("RETENTION_TRANSCRIPT_DAYS", 30)
    retention_transcript_max_days: int = _days("RETENTION_TRANSCRIPT_MAX_DAYS", 365)
    retention_job_days: int = _days("RETENTION_JOB_DAYS", 90)
    retention_job_max_days: int = _days("RETENTION_JOB_MAX_DAYS", 365)
    retention_receipt_days: int = _days("RETENTION_RECEIPT_DAYS", 365)

    @model_validator(mode="after")
    def _defaults_within_caps(self) -> RetentionSettings:
        self.retention_limits()  # a default beyond its cap: ValueError
        return self

    def retention_limits(self) -> Limits:
        caps = {k: "retention_{}_max_{}".format(*k.rsplit("_", 1)) for k in KINDS}
        pairs = {k: (getattr(self, f"retention_{k}"), getattr(self, caps[k])) for k in KINDS}
        return Limits.configured(pairs, self.retention_receipt_days)


class Settings(
    ProxySettings,
    BlobSettings,
    JobSettings,
    WebhookSettings,
    RetentionSettings,
    QuotaSettings,
    MediaBudgetSettings,
    ObservabilitySettings,
    DatabaseSettings,
):
    """The API process."""

    model_config = _COMMON

    max_upload_bytes: int = Field(default=2 * 1024 * 1024 * 1024, alias="MAX_UPLOAD_BYTES")  # 2 GB

    def tenant_upload_slots(self) -> int:
        """Uploads one tenant may have in progress at once."""
        return self.max_concurrent_uploads_per_tenant or max(1, self.max_concurrent_uploads // 2)

    # Uploads received at once: one more is answered 503 with Retry-After before its
    # body is read. Threads for blob store calls (uploads, transcript reads, deletes),
    # apart from the default thread pool that short calls use.
    max_concurrent_uploads: int = Field(default=8, ge=1, le=1000, alias="MAX_CONCURRENT_UPLOADS")
    # Uploads one tenant may have in progress at once (per API process); 0: half of
    # MAX_CONCURRENT_UPLOADS, at least 1. One more gets 503 `busy` with Retry-After.
    max_concurrent_uploads_per_tenant: int = Field(default=0, ge=0, le=1000, alias="MAX_CONCURRENT_UPLOADS_PER_TENANT")
    # A slow upload holds a slot: after UPLOAD_RATE_GRACE_SECS its body must have arrived
    # at UPLOAD_MIN_BYTES_PER_SEC on average, else 408 `request_timeout` and the
    # connection is closed. 0 turns the check off.
    upload_min_bytes_per_sec: int = Field(default=16 * 1024, ge=0, alias="UPLOAD_MIN_BYTES_PER_SEC")
    upload_rate_grace_secs: float = Field(default=30.0, gt=0, le=3600, alias="UPLOAD_RATE_GRACE_SECS")
    blob_io_threads: int = Field(default=16, ge=1, le=256, alias="BLOB_IO_THREADS")
    # Transcript views and exports (JSON with words=false or a time range, VTT, SRT, text)
    # are rendered in the blob I/O threads. One tenant may have this many renders in
    # progress at once (per API process); one more gets 503 `busy` with Retry-After.
    transcript_renders_per_tenant: int = Field(default=2, ge=1, le=64, alias="TRANSCRIPT_RENDERS_PER_TENANT")
    # Rendered views and exports kept in memory (per API process, least recently used
    # first out); a repeated request is answered from it. 0 turns the cache off.
    transcript_render_cache_mb: int = Field(default=64, ge=0, le=4096, alias="TRANSCRIPT_RENDER_CACHE_MB")
    # The largest transcript (its JSON size) a view or export is rendered from; a larger
    # one answers 413 `too_large` (the whole JSON document is still served, streamed).
    transcript_render_max_mb: int = Field(default=64, ge=1, le=512, alias="TRANSCRIPT_RENDER_MAX_MB")

    def render_slots(self) -> int:
        """Transcript renders in progress at once per API process, all tenants together:
        a quarter of the blob I/O threads, at least 1 (the rest stay for uploads and reads)."""
        return max(1, self.blob_io_threads // 4)

    # Apply pending schema migrations at start (store.migrate). Turn off when a
    # deployment runs `specivo-speech migrate` as a separate step: the process then
    # refuses to start while the database is not at the current schema.
    migrate_on_start: bool = Field(default=True, alias="MIGRATE_ON_START")
    # /v1/openapi.json without a key (there is no HTML API browser).
    api_docs_enabled: bool = Field(default=True, alias="API_DOCS_ENABLED")
    # How long an Idempotency-Key is remembered (24 hours), and the lock of a request
    # still running: taken for IDEMPOTENCY_LOCK_SECS, renewed every
    # IDEMPOTENCY_LOCK_RENEW_SECS while the request (an upload) runs. A lock that ran
    # out (its request died) may be taken over by a retry.
    idempotency_ttl_secs: int = Field(default=86400, ge=60, le=7 * 86400, alias="IDEMPOTENCY_TTL_SECS")
    idempotency_lock_secs: int = Field(default=90, ge=10, le=3600, alias="IDEMPOTENCY_LOCK_SECS")
    idempotency_lock_renew_secs: int = Field(default=30, ge=1, le=1800, alias="IDEMPOTENCY_LOCK_RENEW_SECS")
    # Rows a filtered list reads at most per page; a page may come back short (even
    # empty) with a next_cursor when its filters match few of them.
    list_scan_budget: int = Field(default=1000, ge=200, le=100_000, alias="LIST_SCAN_BUDGET")

    @model_validator(mode="after")
    def _lock_renewed_in_time(self) -> Settings:
        if self.idempotency_lock_renew_secs * 2 > self.idempotency_lock_secs:
            raise ValueError("IDEMPOTENCY_LOCK_RENEW_SECS must be at most half of IDEMPOTENCY_LOCK_SECS")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


SandboxMode = Literal["required", "best_effort", "off"]


def _default_media_sandbox() -> SandboxMode:
    return "required" if sys.platform.startswith("linux") else "off"


class SandboxSettings(SettingsBase):
    """The sandbox of the media tools (daemon and realtime worker): ``required`` (the
    default on Linux: a process that runs them refuses to start without Landlock),
    ``best_effort`` (a warning instead), ``off`` (the default elsewhere)."""

    model_config = _COMMON

    media_sandbox: SandboxMode = Field(default=_default_media_sandbox(), alias="MEDIA_SANDBOX")


class RealtimeSettings(ProxySettings, SandboxSettings, ObservabilitySettings):
    """The realtime recognize worker (database and keys: ``Settings``)."""

    model_config = _COMMON

    host: str = Field(default="0.0.0.0", alias="REALTIME_HOST")
    port: int = Field(default=8000, alias="REALTIME_PORT")
    # The models this worker loads at start and keeps loaded (comma-separated catalogue
    # ids, each with the capability `recognize`); the first is the default of a request
    # that names neither a model nor a language. Empty: REALTIME_MODEL alone.
    models: str = Field(default="", alias="REALTIME_MODELS")
    # Deprecated in 0.2.0: one pinned model; read only when REALTIME_MODELS is empty.
    model: str = Field(default="gigaam-v4-ctc", alias="REALTIME_MODEL")
    device: str = Field(default="cpu", alias="DEVICE")
    # CTranslate2 compute type of a pinned Whisper model (GigaAM ignores it); its own name,
    # so the daemon's COMPUTE_TYPE (float16 for a GPU) in a shared .env does not apply here.
    compute_type: str = Field(default="int8", alias="REALTIME_COMPUTE_TYPE")
    # Memory in MB the pinned models may take together, by their catalogue memory_mb: on
    # the CPU (0: no check; the container's limit is the operator's sizing) and on a CUDA
    # card (0: 90 % of the card). Pinned models that do not fit keep the worker not ready
    # (/readyz 503; the log says why).
    memory_budget_mb: int = Field(default=0, ge=0, alias="REALTIME_MEMORY_BUDGET_MB")
    gpu_memory_budget_mb: int = Field(default=0, ge=0, alias="REALTIME_GPU_MEMORY_BUDGET_MB")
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

    @field_validator("models")
    @classmethod
    def _model_list(cls, v: str) -> str:
        names = list(dict.fromkeys(name.strip() for name in v.split(",") if name.strip()))
        if len(names) > MAX_PINNED_MODELS:
            raise ValueError(f"REALTIME_MODELS: at most {MAX_PINNED_MODELS} models")
        return ",".join(names)

    def pinned_model_ids(self) -> tuple[str, ...]:
        """The pinned models in order: ``REALTIME_MODELS``, else ``REALTIME_MODEL``."""
        return tuple(self.models.split(",")) if self.models else (self.model,)


@lru_cache
def get_realtime_settings() -> RealtimeSettings:
    return RealtimeSettings()


# Under the user's data directory when MODELS_DIR is unset (a native install); the
# images set MODELS_DIR=/models.
_MODELS_SUBDIR = Path("specivo-speech") / "models"


def default_models_dir() -> Path:
    """``$XDG_DATA_HOME/specivo-speech/models``, else ``~/.local/share/specivo-speech/models``
    (the same path on Linux and macOS)."""
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(data_home) if data_home and Path(data_home).is_absolute() else Path.home() / ".local" / "share"
    return base / _MODELS_SUBDIR


class EngineSettings(CatalogueSettings):
    """Read by the engines when they load a model (batch daemon, realtime worker, the
    ``models`` command)."""

    model_config = _COMMON

    # The one directory every model weight and library cache lives in (core.models_dir).
    models_dir: Path = Field(default_factory=default_models_dir, alias="MODELS_DIR")
    # true (default): workers only read the directory (a read-only mount; models are
    # installed ahead of time with `specivo-speech models install`). false: the start-up
    # check wants it writable. Workers never download either way; `models install`
    # always writes.
    models_read_only: EnvFlag = Field(default=True, alias="MODELS_READ_ONLY")
    # Only `models install` uses it (gated models); never stored, never sent elsewhere.
    hf_token: SecretStr | None = Field(default=None, alias="HF_TOKEN")
    # The model hub `models install` downloads from (a mirror for an air-gapped site).
    hf_endpoint: str = Field(default="https://huggingface.co", alias="HF_ENDPOINT")
    whisper_threads: int = Field(default=8, alias="WHISPER_THREADS")
    # Unset: the engine's own default.
    torch_num_threads: int | None = Field(default=None, alias="TORCH_NUM_THREADS")
    gigaam_batch_size: int | None = Field(default=None, alias="GIGAAM_BATCH_SIZE")
    # Chunks a Whisper recogniser decodes at once (each padded to 30 s).
    whisper_batch_size: int = Field(default=16, ge=1, le=256, alias="WHISPER_BATCH_SIZE")
    # Voice activity (silero-vad), the one pass the chunk planner cuts at.
    vad_threshold: float = Field(default=0.5, gt=0.0, lt=1.0, alias="VAD_THRESHOLD")
    vad_min_speech_ms: int = Field(default=250, ge=0, le=10_000, alias="VAD_MIN_SPEECH_MS")
    vad_min_silence_ms: int = Field(default=500, ge=0, le=10_000, alias="VAD_MIN_SILENCE_MS")
    vad_speech_pad_ms: int = Field(default=400, ge=0, le=2_000, alias="VAD_SPEECH_PAD_MS")
    # Language identification (pipeline.languages): starting values, to be tuned.
    # Whole file: a winner under this share warns language_uncertain; two languages
    # above LANGUAGE_MIXED_SHARE each warn mixed_language_suspected.
    language_uncertain_share: float = Field(default=0.6, ge=0.0, le=1.0, alias="LANGUAGE_UNCERTAIN_SHARE")
    language_mixed_share: float = Field(default=0.3, ge=0.0, le=1.0, alias="LANGUAGE_MIXED_SHARE")
    # Per chunk: a chunk shorter than this, or less sure than LANGUAGE_MIN_CONFIDENCE,
    # takes the language of its longer neighbour.
    language_min_run_ms: int = Field(default=3000, ge=0, le=60_000, alias="LANGUAGE_MIN_RUN_MS")
    language_min_confidence: float = Field(default=0.5, ge=0.0, le=1.0, alias="LANGUAGE_MIN_CONFIDENCE")
    # A single chunk between two runs of another language keeps its own only when longer
    # and surer than these.
    language_island_ms: int = Field(default=5000, ge=0, le=60_000, alias="LANGUAGE_ISLAND_MS")
    language_island_confidence: float = Field(default=0.8, ge=0.0, le=1.0, alias="LANGUAGE_ISLAND_CONFIDENCE")
    # The most languages one file is routed to; the smallest beyond it are merged.
    max_languages: int = Field(default=3, ge=1, le=5, alias="MAX_LANGUAGES")

    @field_validator("models_dir", mode="after")
    @classmethod
    def _absolute_models_dir(cls, v: Path) -> Path:
        return v.expanduser().absolute()

    @field_validator("hf_endpoint")
    @classmethod
    def _https_hub(cls, v: str) -> str:
        """The hub token goes to this address: https only (http only to this machine)."""
        from urllib.parse import urlsplit

        parts = urlsplit(v)
        local = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
        if not parts.hostname or not (parts.scheme == "https" or local):
            raise ValueError("an https URL (http only for localhost)")
        return v.rstrip("/")

    def hf_token_value(self) -> str | None:
        """The Hugging Face token itself, for the library call that needs it."""
        return self.hf_token.get_secret_value() if self.hf_token is not None else None


def load_engine_settings() -> EngineSettings:
    """Fresh from the environment on every call."""
    return EngineSettings()


# A pool name: also part of the notification channel ``speech_jobs_<pool>``.
POOL_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,39}$"


class QueueSettings(RunningLimitSettings):
    """The job queue as a worker sees it (see ``queue.config.QueueConfig``).

    A claimed job holds a lease of ``JOB_LEASE_SECS``, extended every
    ``JOB_HEARTBEAT_SECS``. A job whose lease ran out (its worker died) goes back to the
    queue on the next sweep (every ``JOB_SWEEP_SECS``) and counts a lease loss; after
    ``MAX_LEASE_LOSSES`` it fails. A transient failure waits a backoff with jitter. On
    SIGTERM a worker hands its job back within ``WORKER_SHUTDOWN_GRACE_SECS`` (plus
    ``WORKER_FINISH_GRACE_SECS`` for a job already storing its result).
    """

    model_config = _COMMON

    # inference: transcription (loads models); media: ffmpeg work (probe, prepare). A
    # daemon with both runs every job alone; production splits them (compose files).
    worker_pools: str = Field(default=",".join(DEFAULT_WORKER_POOLS), alias="WORKER_POOLS")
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
    # Affinity: an inference worker prefers, within the best priority, a job whose models
    # it holds, but never skips a job that has been claimable this long (0: no affinity).
    claim_affinity_max_skip_secs: float = Field(default=120.0, ge=0, alias="CLAIM_AFFINITY_MAX_SKIP_SECS")
    # How many of the best claimable jobs a claim looks at for one whose models are held.
    claim_affinity_window: int = Field(default=32, ge=1, le=1000, alias="CLAIM_AFFINITY_WINDOW")
    # Ageing: a queued job's priority counts one higher for every PRIORITY_AGING_MINUTES it
    # has been claimable, up to 9, so low priorities are delayed but never stuck (0: off).
    priority_aging_minutes: float = Field(default=30.0, ge=0, le=10_000, alias="PRIORITY_AGING_MINUTES")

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


class MediaSettings(SandboxSettings, MediaBudgetSettings, AudioQuotaSettings):
    """What the media worker accepts and how ffmpeg and ffprobe are limited (``media``).

    Every tool run gets a wall-clock limit of ``MEDIA_TOOL_TIMEOUT_SECS`` plus
    ``MEDIA_TOOL_TIMEOUT_FACTOR`` seconds per second of media (the probe:
    ``MEDIA_PROBE_TIMEOUT_SECS``), a CPU-time limit of that times
    ``MEDIA_THREADS``, an address-space limit of ``MEDIA_TOOL_MEMORY_MB`` (Linux), and
    an output size limit from the preset. 0 turns the memory limit off (rely on the
    container's limit).
    """

    model_config = _COMMON

    media_max_input_bytes: int = Field(default=2 * 1024 * 1024 * 1024, ge=1024, alias="MEDIA_MAX_INPUT_BYTES")
    media_max_streams: int = Field(default=16, ge=1, le=256, alias="MEDIA_MAX_STREAMS")
    media_probe_timeout_secs: float = Field(default=30.0, gt=0, alias="MEDIA_PROBE_TIMEOUT_SECS")
    media_tool_timeout_secs: float = Field(default=60.0, gt=0, alias="MEDIA_TOOL_TIMEOUT_SECS")
    media_tool_timeout_factor: float = Field(default=0.5, ge=0, alias="MEDIA_TOOL_TIMEOUT_FACTOR")
    media_tool_memory_mb: int = Field(default=1024, ge=0, alias="MEDIA_TOOL_MEMORY_MB")
    media_threads: int = Field(default=2, ge=1, le=64, alias="MEDIA_THREADS")
    # All outputs of one conversion job together, in bytes (added in 0.2.0).
    media_max_output_bytes: int = Field(default=4 * 1024 * 1024 * 1024, ge=1024 * 1024, alias="MEDIA_MAX_OUTPUT_BYTES")


class DaemonSettings(
    QueueSettings,
    MediaSettings,
    EngineSettings,
    BlobSettings,
    JobSettings,
    WebhookSettings,
    ObservabilitySettings,
    DatabaseSettings,
):
    """The batch daemon."""

    model_config = _COMMON

    device: str = Field(default="cuda", alias="DEVICE")
    compute_type: str = Field(default="float16", alias="COMPUTE_TYPE")
    diarize_device: str | None = Field(default=None, alias="DIARIZE_DEVICE")
    # The model pool (engines.pool). Memory in MB the loaded models may take, by their
    # catalogue memory_mb: on the CPU and Apple MPS (0: 75 % of the container's memory
    # limit, else of the machine's memory), and on a CUDA card (0: 90 % of the card).
    worker_memory_budget_mb: int = Field(default=0, ge=0, alias="WORKER_MEMORY_BUDGET_MB")
    worker_gpu_memory_budget_mb: int = Field(default=0, ge=0, alias="WORKER_GPU_MEMORY_BUDGET_MB")
    # Catalogue ids loaded at start and never unloaded (comma-separated).
    warm_models: str = Field(default="", alias="WARM_MODELS")
    # Aligners (one per language) kept loaded at most; one more unloads the least valuable.
    aligners_kept: int = Field(default=2, ge=1, le=16, alias="ALIGNERS_KEPT")
    # Unload a model (warm ones excepted) not used for this many seconds; 0 keeps it.
    model_idle_unload_secs: float = Field(default=0.0, ge=0, alias="MODEL_IDLE_UNLOAD_SECS")
    # Exit with code 0 after this many seconds without a job (from the start or the last
    # job's end); 0 never exits. The service never powers a host off: a host unit reacts
    # to the exit (deploy/gpu-vm/systemd).
    idle_exit_after_secs: float = Field(default=0.0, ge=0, alias="IDLE_EXIT_AFTER_SECS")
    migrate_on_start: EnvFlag = Field(default=True, alias="MIGRATE_ON_START")

    @field_validator("warm_models")
    @classmethod
    def _warm_list(cls, v: str) -> str:
        return ",".join(dict.fromkeys(name.strip() for name in v.split(",") if name.strip()))

    def warm_model_ids(self) -> tuple[str, ...]:
        return tuple(self.warm_models.split(",")) if self.warm_models else ()


class HousekeeperSettings(RetentionSettings, BlobSettings, WebhookSettings, ObservabilitySettings, DatabaseSettings):
    """The housekeeper process (``specivo_speech.housekeeper``). Added in 0.2.0."""

    model_config = _COMMON

    # The retention sweep: every HOUSEKEEPER_SWEEP_SECS, at most HOUSEKEEPER_SWEEP_BATCH
    # rows per step and HOUSEKEEPER_SWEEP_MAX_SECS per run (the rest in the next run).
    housekeeper_sweep_secs: float = Field(default=300.0, gt=0, le=86400, alias="HOUSEKEEPER_SWEEP_SECS")
    housekeeper_sweep_batch: int = Field(default=500, ge=1, le=10_000, alias="HOUSEKEEPER_SWEEP_BATCH")
    housekeeper_sweep_max_secs: float = Field(default=120.0, gt=0, alias="HOUSEKEEPER_SWEEP_MAX_SECS")
    migrate_on_start: EnvFlag = Field(default=True, alias="MIGRATE_ON_START")


def load_daemon_settings() -> DaemonSettings:
    """Fresh from the environment on every call (not cached, see the module docstring)."""
    return DaemonSettings()


def load_database_settings() -> DatabaseSettings:
    return DatabaseSettings()

"""What repositories return: frozen dataclasses, the same on every dialect and driver.

``from_row`` builds one from a SQLAlchemy row mapping, taking only the dataclass's
fields, and normalises driver UUID types to ``uuid.UUID`` (a driver may return its own
UUID class; equality and hashing with ``uuid.UUID`` must hold everywhere).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Any


def _normalise(value: Any) -> Any:
    if isinstance(value, uuid.UUID) and type(value) is not uuid.UUID:
        return uuid.UUID(str(value))
    return value


def from_row[T](cls: type[T], row: Mapping[Any, Any]) -> T:
    names = [f.name for f in fields(cls)]  # ty: ignore[invalid-argument-type]
    return cls(**{name: _normalise(row[name]) for name in names})


@dataclass(frozen=True, slots=True)
class TenantRow:
    id: uuid.UUID
    name: str
    status: str
    policy: dict[str, Any]
    quotas: dict[str, Any]
    retention: dict[str, Any]
    default_language: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class KeyRow:
    id: uuid.UUID
    tenant_id: uuid.UUID
    name: str
    prefix: str
    scopes: list[str]
    local_only: bool
    allowed_cidrs: list[str] | None
    rate_limits: dict[str, Any] | None
    expires_at: datetime | None
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    # The key may send audio to remote engines (added in 0.4.0).
    remote_allowed: bool
    # ``last_used_at`` is under ``keys.LAST_USED_EVERY_SECS`` old, on the database's clock
    # when the row was read: no new write is due.
    used_recently: bool


@dataclass(frozen=True, slots=True)
class KeyAuth(KeyRow):
    """A key as authentication reads it: with its tenant's quotas (the rate limits)."""

    tenant_quotas: dict[str, Any]


@dataclass(frozen=True, slots=True)
class KeyListing:
    """A key with its tenant's name, for the command line (never the key itself)."""

    tenant_name: str
    name: str
    prefix: str
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    expires_at: datetime | None
    remote_allowed: bool
    # ``expires_at`` had passed when listed, on the database's clock.
    expired: bool


@dataclass(frozen=True, slots=True)
class FileRow:
    id: uuid.UUID
    tenant_id: uuid.UUID
    status: str
    role: str
    blob_key: str | None
    bytes: int | None
    sha256: str | None
    filename: str | None
    client_ref: str | None
    metadata: dict[str, Any] | None
    expires_at: datetime | None
    deleted_at: datetime | None
    created_at: datetime
    updated_at: datetime
    # ``expires_at`` had passed when the row was read, on the database's clock (the one
    # the expiry sweep goes by), never the reading process's own.
    expired: bool
    # The probe of the content (container, streams, duration); null until probed.
    media: dict[str, Any] | None = None
    # The file this one was made from (the recognition audio of an upload, later
    # conversions and edits).
    derived_from_id: uuid.UUID | None = None
    # An upload kept this long after its last job ended; None: ``expires_at`` is fixed;
    # 0 (``files.KEPT``) with no ``expires_at``: kept until deleted by its period.
    keep_after_use_secs: int | None = None
    # Whether it gets a ``file.expiring`` event.
    notify_before_expiry: bool = True


@dataclass(frozen=True, slots=True)
class DeletionReceiptRow:
    id: uuid.UUID
    tenant_id: uuid.UUID
    cause: str
    key_id: uuid.UUID | None
    job_id: uuid.UUID | None
    file_ids: list[str]
    blobs: int
    blobs_removed: int
    created_at: datetime
    completed_at: datetime | None
    transcript_ids: list[str] = field(default_factory=list)
    job_ids: list[str] = field(default_factory=list)
    counts: dict[str, int] | None = None


@dataclass(frozen=True, slots=True)
class JobRow:
    id: uuid.UUID
    tenant_id: uuid.UUID
    key_id: uuid.UUID | None
    type: str
    status: str
    stage: str | None
    pool: str
    priority: int
    request: dict[str, Any]
    plan: dict[str, Any] | None
    stages: list[dict[str, Any]] | None
    progress: float | None
    primary_model_id: str | None
    input_file_id: uuid.UUID | None
    attempts: int
    max_attempts: int
    run_after: datetime
    claimed_by: uuid.UUID | None
    lease_expires_at: datetime | None
    handbacks: int
    lease_losses: int
    handovers: int
    cancel_requested: bool
    result: dict[str, Any] | None
    error: dict[str, Any] | None
    warnings: list[dict[str, Any]] | None
    client_ref: str | None
    metadata: dict[str, Any] | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    # When the record is deleted (set when the job ends; null: open, or kept).
    expires_at: datetime | None = None
    # The job's audio for the quotas: estimated at submit, probed by the media worker.
    audio_ms: int | None = None
    # The W3C traceparent its spans continue (core.tracing).
    trace_parent: str | None = None
    # The webhook endpoint its events go to; None: the tenant's default, else every subscribed one.
    webhook_endpoint_id: uuid.UUID | None = None
    # The expected size of its outputs, counted as stored while it is open (a conversion or an edit).
    reserved_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class JobEventRow:
    id: int
    job_id: uuid.UUID
    at: datetime
    kind: str
    data: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class TranscriptRow:
    id: uuid.UUID
    tenant_id: uuid.UUID
    job_id: uuid.UUID
    blob_key: str
    bytes: int  # stored (compressed) size
    sha256: str  # of the stored bytes
    json_bytes: int  # size of the JSON document
    format_version: int
    created_at: datetime
    expires_at: datetime | None = None
    # A tombstone: the content is gone (``expiry`` or ``api``).
    deleted_at: datetime | None = None
    deleted_by: str | None = None


@dataclass(frozen=True, slots=True)
class WorkerRow:
    id: uuid.UUID
    kind: str
    pool: str | None
    host: str
    version: str
    devices: list[dict[str, Any]]
    models: list[str]
    installed: list[str]
    state: str
    current_job_id: uuid.UUID | None
    started_at: datetime
    heartbeat_at: datetime
    # What its ffmpeg has for the presets (a media worker; ``core.conversions``); None: not checked.
    encoders: list[str] | None = None

    @property
    def pools(self) -> list[str]:
        return pool_names(self.pool)


def pool_names(pool: str | None) -> list[str]:
    """A worker's pools, stored comma-separated in the order it claims them."""
    return list(dict.fromkeys(p for p in (pool or "").split(",") if p))


@dataclass(frozen=True, slots=True)
class BlobRef:
    """A row that names a stored blob: what the blob sweep checks against the store."""

    tenant_id: uuid.UUID
    id: uuid.UUID
    blob_key: str


@dataclass(frozen=True, slots=True)
class WebhookEndpointRow:
    """A webhook endpoint. ``secret`` and ``previous_secret`` are sealed (core.secrets)."""

    id: uuid.UUID
    tenant_id: uuid.UUID
    url: str
    description: str | None
    events: list[str]
    enabled: bool
    disabled_reason: str | None
    secret: str
    previous_secret: str | None
    previous_secret_expires_at: datetime | None
    failing_since: datetime | None
    created_at: datetime
    updated_at: datetime
    # The tenant's default endpoint (events of jobs that name none, and of files).
    is_default: bool = False


@dataclass(frozen=True, slots=True)
class WebhookDeliveryRow:
    id: uuid.UUID
    tenant_id: uuid.UUID
    endpoint_id: uuid.UUID
    event_id: uuid.UUID
    event_type: str
    subject_id: uuid.UUID | None
    body: str
    status: str
    attempts: int
    next_attempt_at: datetime
    last_attempt_at: datetime | None
    last_status_code: int | None
    last_error: str | None
    last_response: str | None
    delivered_at: datetime | None
    redelivery_of: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class OutboxEventRow:
    id: uuid.UUID
    tenant_id: uuid.UUID
    type: str
    subject_id: uuid.UUID | None
    payload: dict[str, Any]
    created_at: datetime
    # The endpoint it goes to when its writer knew it (``job.deleted``).
    endpoint_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class VendorCredentialRow:
    """A vendor credential of a tenant (``tenant_id``) or of the deployment (None). The
    secret stays sealed here; only a worker opens it, for one job."""

    id: uuid.UUID
    tenant_id: uuid.UUID | None
    vendor: str
    label: str | None
    endpoint: str
    region: str | None
    sealed_secret: str | None  # None when read without it
    created_at: datetime
    updated_at: datetime

    @property
    def scope(self) -> str:
        return "deployment" if self.tenant_id is None else "tenant"

    def __repr__(self) -> str:  # the sealed secret is not shown either
        return f"VendorCredentialRow(id={self.id}, scope={self.scope}, vendor={self.vendor})"

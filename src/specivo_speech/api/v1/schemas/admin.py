"""The operator's deployment status (``GET /v1/admin/status``).

Part of the ``/v1`` contract: fields and known values are only added. Nothing here names
a host, an address, a path, a bucket, a tenant or any content.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import AwareDatetime, Field

from specivo_speech.api.v1.schemas.common import ListQuery, Page, ResponseModel, open_string
from specivo_speech.core.audit_actors import ACTOR_KINDS

WORKER_KINDS = ("inference", "media", "housekeeper")
WORKER_STATES = ("starting", "loading", "idle", "busy", "draining", "error")
BLOB_STORE_KINDS = ("local", "s3")


HEALTH_STATES = ("ok", "unavailable")


class DependencyHealth(ResponseModel):
    """A service this deployment depends on, as the answering API process sees it."""

    status: str = open_string(
        HEALTH_STATES,
        "`ok`: it answered a probe within 5 seconds; `unavailable`: it failed or timed out (the error's type "
        "is in the server log, never here).",
    )
    latency_ms: int | None = Field(
        description="Time for this API process to get the probe's answer, in milliseconds, including the wait "
        "for a connection or an I/O thread; null when `unavailable`."
    )


class DatabaseHealth(DependencyHealth):
    """The database. The status is read from it, so today a database that does not answer makes the operation
    fail with 503 `not_ready` and a 200 always says `ok`. Should a later release answer without it, it says
    `unavailable` and `pools` and `workers` are empty lists."""


class BlobStoreHealth(DependencyHealth):
    """The blob store: uploads, transcripts, stage checkpoints. Probed with a lookup of a key no tenant owns."""

    kind: str = open_string(BLOB_STORE_KINDS, "The configured store (`BLOB_STORE`).")


class PoolStatus(ResponseModel):
    """One worker pool's open jobs over every tenant."""

    name: str = Field(
        description="The pool's name: an identifier the deployment chooses (`^[a-z][a-z0-9_]{0,39}$`). The "
        "built-in pools `media` and `inference` are always listed."
    )
    queued: int = Field(
        description="Jobs waiting in the pool (its depth), including those waiting for a retry's backoff and "
        "those of suspended tenants."
    )
    running: int = Field(description="Jobs a worker holds a lease on.")
    expired_leases: int = Field(
        description="Running jobs whose lease ran out (their worker stopped answering) and that the lease sweep "
        "has not put back yet. Above zero for long: no daemon runs the sweep."
    )
    queued_audio_secs: float = Field(
        description="Added in 0.3.0. Audio of the queued jobs in seconds: the probed duration, or before the probe "
        "the input's size at `ADMISSION_AUDIO_KBPS`; jobs queued before 0.3.0 count 0."
    )
    oldest_wait_secs: float = Field(
        description="Added in 0.3.0. How long the pool's longest-waiting claimable job has waited, in seconds, by "
        "the database's clock (since it became claimable in this pool: submitted, handed over, or its retry's "
        "backoff over); 0 when no job waits. Growing while `workers` is above zero: the pool is short of capacity."
    )
    workers: int = Field(
        description="The entries of `workers` that claim from the pool, in any state (`starting`, `draining` and "
        "`error` included) and of any kind. `GET /v1/capabilities` counts differently: there `pools` lists only "
        "the inference workers that can take a job."
    )


class WorkerStatus(ResponseModel):
    """A live worker: heard from within the last 300 seconds and not stopped."""

    id: uuid.UUID
    kind: str = open_string(
        WORKER_KINDS,
        "`inference`: it has a model pool (and by default claims `media` jobs too); `media`: ffmpeg only; "
        "`housekeeper` (added in 0.2.0): webhook delivery and the retention sweeps, no pools.",
    )
    pools: list[str] = Field(description="The pools it claims jobs from.")
    state: str = open_string(WORKER_STATES, "What it reported last.")
    version: str = Field(description="The release it runs.")
    installed_models: list[str] = Field(
        description="Catalogue ids it can load (installed in its models directory); see `GET /v1/models`."
    )
    loaded_models: list[str] = Field(description="Catalogue ids it holds in memory now.")
    current_job_id: uuid.UUID | None = Field(description="The job it runs now, of any tenant.")
    started_at: datetime
    heartbeat_at: datetime = Field(description="Its last sign of life.")
    encoders: list[str] | None = Field(
        default=None,
        description="The conversion presets' encoders its ffmpeg has (`libopus`, `aac`, `flac`), checked at its "
        "start; null when it did not check (no `media` pool, an older release, or the check failed). "
        "Added in 0.3.0.",
    )


class AdminStatus(ResponseModel):
    """The deployment: version, database, blob store, the queue by pool, and the live workers."""

    version: str = Field(
        description="The release the answering API process runs (compare `workers[].version` for mixed releases)."
    )
    database: DatabaseHealth
    blob_store: BlobStoreHealth
    pools: list[PoolStatus] = Field(
        description="`media`, then `inference`, then any other pool that `INFERENCE_POOLS` names or that has "
        "open jobs or live workers, by name."
    )
    workers: list[WorkerStatus] = Field(description="Oldest first.")


# -- the audit log (added in 0.3.0) -----------------------------------------------------------------

AUDIT_ACTIONS = (
    "key.created",
    "key.revoked",
    "key.limit_changed",
    "tenant.created",
    "tenant.suspended",
    "tenant.activated",
    "tenant.settings_changed",
    "tenant.purge_requested",
    "tenant.purged",
    "webhook_endpoint.created",
    "webhook_endpoint.updated",
    "webhook_endpoint.deleted",
    "webhook_endpoint.secret_rotated",
    "webhook_endpoint.auto_disabled",
    "webhook_endpoint.previous_secret_revoked",
    "file.deleted",
    "transcript.deleted",
    "job.deleted",
    "auth.throttled",
    "auth.throttle_suppressed",
    "audit_log.read",
    "audit_log.expired",
    "audit_log.addresses_cleared",
    "audit_log.retention_changed",
    "retention.run",
    "schema.migrated",
    "roles.granted",
    "key.remote_changed",
    "vendor_credential.created",
    "vendor_credential.deleted",
    "remote.dispatched",
    "media.tool_killed",
)


class AuditEntry(ResponseModel):
    """One audited action. Holds ids, counts and setting names, never content: no transcript text, file
    names, URLs, client references, metadata, or tenant and key names."""

    id: int = Field(description="Increases with every entry; the order of the log.")
    at: datetime = Field(description="When the action was recorded, on the database's clock.")
    action: str = open_string(AUDIT_ACTIONS, "What happened, `<object>.<verb>`.")
    actor_kind: str = open_string(
        ACTOR_KINDS,
        "`key`: an API request (`actor_key_id`, `ip`, `request_id`); `cli`: an operator's `specivo-speech` "
        "command; `system`: the service itself (the housekeeper, the key check's throttle).",
    )
    actor_key_id: uuid.UUID | None = Field(description="The API key of the request, for `key`.")
    tenant_id: uuid.UUID | None = Field(description="The tenant the action concerns; null for deployment-wide ones.")
    target_kind: str | None = Field(description="What the action concerns: `key`, `tenant`, `file`, ...")
    target_id: str | None = Field(
        description="Its id (for `key_prefix`, only in entries written before 0.4.0: a key's public prefix)."
    )
    ip: str | None = Field(
        description="The client address as the API saw it (after a trusted proxy's forwarding header). "
        "Cleared when the tenant is purged."
    )
    request_id: str | None = Field(
        description="The request's id (`X-Request-Id`). A client may choose it: use it to find log lines, not as proof."
    )
    db_role: str = Field(description="The database role that wrote the entry: which process did it.")
    details: dict[str, Any] = Field(description="Per action: ids, counts and setting names.")


AuditLogPage = Page[AuditEntry]


class AuditLogQuery(ListQuery):
    """Filters of `GET /v1/admin/audit-log`; all optional, combined with AND."""

    tenant_id: uuid.UUID | None = None
    action: str | None = Field(default=None, max_length=64, pattern=r"^[a-z][a-z_]*\.[a-z][a-z_]*$")
    since: AwareDatetime | None = Field(
        default=None, description="Entries recorded at or after this time (with a UTC offset)."
    )
    until: AwareDatetime | None = Field(
        default=None, description="Entries recorded before this time (with a UTC offset)."
    )

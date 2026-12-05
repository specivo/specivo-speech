"""The operator's deployment status (``GET /v1/admin/status``).

Part of the ``/v1`` contract: fields and known values are only added. Nothing here names
a host, an address, a path, a bucket, a tenant or any content.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from specivo_speech.api.v1.schemas.common import ResponseModel, open_string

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


class AdminStatus(ResponseModel):
    """The deployment: version, database, blob store, the queue by pool, and the live workers."""

    version: str = Field(
        description="The release the answering API process runs (compare `workers[].version` for mixed releases)."
    )
    database: DatabaseHealth
    blob_store: BlobStoreHealth
    pools: list[PoolStatus] = Field(
        description="`media`, then `inference`, then any other pool that has open jobs or live workers, by name."
    )
    workers: list[WorkerStatus] = Field(description="Oldest first.")

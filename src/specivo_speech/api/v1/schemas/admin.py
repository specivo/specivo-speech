"""The operator's deployment status (``GET /v1/admin/status``).

Part of the ``/v1`` contract: fields and known values are only added. Nothing here names
a host, an address, a path, a bucket, a tenant or any content.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from specivo_speech.api.v1.schemas.common import ResponseModel, open_string

WORKER_KINDS = ("inference", "media")
WORKER_STATES = ("starting", "loading", "idle", "busy", "draining", "error")
BLOB_STORE_KINDS = ("local", "s3")


class DatabaseHealth(ResponseModel):
    status: str = open_string(
        ("ok",),
        "`ok`: the database answered. The status is read from the database, so when it does not answer the "
        "operation fails with 503 `not_ready` instead.",
    )
    latency_ms: int = Field(description="One round trip (`SELECT 1`), in milliseconds.")


class BlobStoreHealth(ResponseModel):
    kind: str = open_string(BLOB_STORE_KINDS, "The configured store (`BLOB_STORE`).")
    status: str = open_string(
        ("ok", "unavailable"),
        "`ok`: the store answered a lookup within 5 seconds; `unavailable`: it failed or timed out (the reason "
        "is in the server log).",
    )
    latency_ms: int | None = Field(description="The lookup's time in milliseconds; null when `unavailable`.")


class PoolStatus(ResponseModel):
    """One worker pool's open jobs over every tenant."""

    name: str = open_string(("media", "inference"), "The pool. `media` and `inference` are always listed.")
    queued: int = Field(
        description="Jobs waiting in the pool (its depth), including those waiting for a retry's backoff and "
        "those of suspended tenants."
    )
    running: int = Field(description="Jobs a worker holds a lease on.")
    expired_leases: int = Field(
        description="Running jobs whose lease ran out (their worker stopped answering) and that the lease sweep "
        "has not put back yet. Above zero for long: no daemon runs the sweep."
    )
    workers: int = Field(description="Live workers (listed in `workers`) that claim from the pool.")


class WorkerStatus(ResponseModel):
    """A live worker: heard from within the last 300 seconds and not stopped."""

    id: uuid.UUID
    kind: str = open_string(WORKER_KINDS, "What it runs: `inference` (models) or `media` (ffmpeg only).")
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

    version: str = Field(description="The release the answering API process runs.")
    database: DatabaseHealth
    blob_store: BlobStoreHealth
    pools: list[PoolStatus] = Field(
        description="`media`, then `inference`, then any other pool that has open jobs or live workers, by name."
    )
    workers: list[WorkerStatus] = Field(description="Oldest first.")

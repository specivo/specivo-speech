"""Readiness and the operator's deployment status."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter
from dataclasses import dataclass

from sqlalchemy.exc import SQLAlchemyError

from specivo_speech.api.blobs import blob_io
from specivo_speech.api.v1.errors import ErrorCode, retry_later
from specivo_speech.api.v1.schemas.admin import (
    AdminStatus,
    BlobStoreHealth,
    DatabaseHealth,
    PoolStatus,
    WorkerStatus,
)
from specivo_speech.api.v1.services.capabilities import LIVE_WORKER_SECS
from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobStore
from specivo_speech.core import pools
from specivo_speech.core.release import release_version
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import abegin, ping
from specivo_speech.store.repos import jobs, workers
from specivo_speech.store.rows import WorkerRow

log = logging.getLogger("api.status")

# A key no tenant owns: asking the store whether it exists proves the store answers.
_PROBE_TENANT = TenantContext(uuid.UUID(int=0))
_PROBE_KEY = blob_keys.file_content(_PROBE_TENANT, uuid.UUID(int=0))
_PROBE_TIMEOUT_SECS = 5.0
_STATUS_QUERY_TIMEOUT_SECS = 30.0


class ReadyCache:
    """The last readiness result for ``READY_CACHE_SECS``, probed by one request at a time:
    a flood of ``/readyz`` calls costs at most one database and one store call per period."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._result: tuple[float, bool] | None = None

    def clear(self) -> None:
        """Forget the result (tests: each runs in its own event loop, so a new lock too)."""
        self._result = None
        self._lock = asyncio.Lock()

    def _fresh(self) -> bool | None:
        if self._result is not None and time.monotonic() - self._result[0] < READY_CACHE_SECS:
            return self._result[1]
        return None

    async def ready(self, store: BlobStore) -> bool:
        cached = self._fresh()
        if cached is not None:
            return cached
        async with self._lock:
            cached = self._fresh()  # probed by the request this one waited for
            if cached is None:
                cached = await _probe(store)
                self._result = (time.monotonic(), cached)
            return cached


READY_CACHE_SECS = 2.0
READY = ReadyCache()


async def _probe(store: BlobStore) -> bool:
    try:
        await asyncio.wait_for(ping(), _PROBE_TIMEOUT_SECS)
        await asyncio.wait_for(blob_io(store.exists, _PROBE_KEY), _PROBE_TIMEOUT_SECS)
    except Exception as exc:
        log.warning("Not ready: %s", type(exc).__name__)
        return False
    return True


async def check_ready(store: BlobStore) -> None:
    """The database and the blob store answer; else 503 ``not_ready`` (no detail of which).
    The result is reused for ``READY_CACHE_SECS``."""
    if not await READY.ready(store):
        raise retry_later(503, ErrorCode.NOT_READY, "The service is not ready.")


def _ms_since(started: float) -> int:
    return round((time.monotonic() - started) * 1000)


@dataclass(frozen=True)
class _DatabaseRead:
    health: DatabaseHealth
    load: dict[str, jobs.PoolLoad]
    live: list[WorkerRow]


async def _read_database() -> _DatabaseRead:
    """A round trip, then the open jobs by pool and the live workers; 503 ``not_ready``
    (no detail why) when the database fails, does not answer the probe within
    ``_PROBE_TIMEOUT_SECS``, or the reads take over ``_STATUS_QUERY_TIMEOUT_SECS``."""
    phase = "probe"
    try:
        started = time.monotonic()
        await asyncio.wait_for(ping(), _PROBE_TIMEOUT_SECS)
        health = DatabaseHealth(status="ok", latency_ms=_ms_since(started))
        phase = "pool load"
        # Counting a deep backlog reads every queued job's index entry: more time than the probe.
        async with asyncio.timeout(_STATUS_QUERY_TIMEOUT_SECS):
            async with abegin() as conn:
                load = await conn.run_sync(jobs.load_by_pool)
                live = await conn.run_sync(workers.list_live, LIVE_WORKER_SECS)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        log.warning("Status: the database failed during the %s: %s", phase, type(exc).__name__)
        raise retry_later(503, ErrorCode.NOT_READY, "The service is not ready.") from None
    return _DatabaseRead(health=health, load=load, live=live)


async def _blob_store_health(kind: str, store: BlobStore) -> BlobStoreHealth:
    """One lookup of a key no tenant owns, like ``/readyz``; a failure is reported, not raised."""
    started = time.monotonic()
    try:
        await asyncio.wait_for(blob_io(store.exists, _PROBE_KEY), _PROBE_TIMEOUT_SECS)
    except Exception as exc:
        log.warning("Status: the blob store did not answer: %s", type(exc).__name__)
        return BlobStoreHealth(kind=kind, status="unavailable", latency_ms=None)
    return BlobStoreHealth(kind=kind, status="ok", latency_ms=_ms_since(started))


def _pools(load: dict[str, jobs.PoolLoad], live: list[WorkerRow]) -> list[PoolStatus]:
    claimers = Counter(name for w in live for name in w.pools)
    fixed = [pools.MEDIA, pools.INFERENCE]
    names = fixed + sorted((set(load) | set(claimers)) - set(fixed))
    empty = jobs.PoolLoad()
    return [
        PoolStatus(
            name=name,
            queued=load.get(name, empty).queued,
            running=load.get(name, empty).running,
            expired_leases=load.get(name, empty).expired_leases,
            workers=claimers[name],
        )
        for name in names
    ]


def _worker(row: WorkerRow) -> WorkerStatus:
    return WorkerStatus(
        id=row.id,
        kind=row.kind,
        pools=row.pools,
        state=row.state,
        version=row.version,
        installed_models=list(row.installed),
        loaded_models=list(row.models),
        current_job_id=row.current_job_id,
        started_at=row.started_at,
        heartbeat_at=row.heartbeat_at,
    )


async def admin_status(settings: Settings, store: BlobStore) -> AdminStatus:
    """The operator's view of the deployment. Reads no tenant's content and names no host,
    address, path or bucket."""
    read, blob_store = await asyncio.gather(_read_database(), _blob_store_health(settings.blob_store, store))
    return AdminStatus(
        version=release_version(),
        database=read.health,
        blob_store=blob_store,
        pools=_pools(read.load, read.live),
        workers=[_worker(w) for w in read.live],
    )

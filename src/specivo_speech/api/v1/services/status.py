"""Readiness, the model list and the operator's deployment status."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import time
import uuid

import psutil

from specivo_speech.api.blobs import blob_io
from specivo_speech.api.v1.errors import ErrorCode, retry_later
from specivo_speech.api.v1.schemas.service import (
    AdminStatus,
    DiskUsage,
    GpuInfo,
    JobStatusCount,
    ModelList,
    ModelResource,
    WorkerStatus,
)
from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobStore
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.registry import model_registry as reg
from specivo_speech.store.engine import abegin, ping
from specivo_speech.store.repos import jobs, workers

log = logging.getLogger("api.status")

# A worker counts as live when it was heard from within this many seconds.
LIVE_WORKER_SECS = 300.0
# A key no tenant owns: asking the store whether it exists proves the store answers.
_PROBE_TENANT = TenantContext(uuid.UUID(int=0))
_PROBE_KEY = blob_keys.file_content(_PROBE_TENANT, uuid.UUID(int=0))
_PROBE_TIMEOUT_SECS = 5.0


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


def models(settings: Settings) -> ModelList:
    default_id = settings.default_model or reg.DEFAULT_MODEL_ID
    return ModelList(
        data=[
            ModelResource(
                id=s.id,
                label=s.label,
                engine=s.engine,
                languages=list(s.languages),
                default_language=s.default_language,
                default=s.id == default_id,
                available=reg.is_available(s),
                capabilities={**s.capabilities(), "diarization": "pyannote" in s.diarization},
            )
            for s in reg.enabled_models(settings.enabled_model_ids())
        ]
    )


def _gpu_info() -> GpuInfo:
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.total,memory.used,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return GpuInfo(available=False)
    if result.returncode == 0:
        return GpuInfo(available=True, info=result.stdout.strip())
    return GpuInfo(available=False)


def _disk_usage(where: str) -> DiskUsage | None:
    try:
        usage = psutil.disk_usage(where)
    except (FileNotFoundError, PermissionError):
        return None
    gb = 1024**3
    return DiskUsage(
        total_gb=round(usage.total / gb, 2),
        used_gb=round(usage.used / gb, 2),
        free_gb=round(usage.free / gb, 2),
        percent=usage.percent,
    )


async def admin_status(settings: Settings) -> AdminStatus:
    async with abegin() as conn:
        live = await conn.run_sync(workers.list_live, LIVE_WORKER_SECS)
        counts = await conn.run_sync(jobs.count_by_status)
    # nvidia-smi may take seconds and statvfs may block on a network mount: off the loop.
    gpu_info, disk_usage = await asyncio.gather(
        asyncio.to_thread(_gpu_info), asyncio.to_thread(_disk_usage, settings.disk_path())
    )
    return AdminStatus(
        workers=[
            WorkerStatus(
                id=w.id,
                kind=w.kind,
                pool=w.pool,
                state=w.state,
                models=list(w.models),
                current_job_id=w.current_job_id,
                started_at=w.started_at,
                heartbeat_at=w.heartbeat_at,
            )
            for w in live
        ],
        jobs=JobStatusCount(**counts),
        gpu_info=gpu_info,
        disk_usage=disk_usage,
    )

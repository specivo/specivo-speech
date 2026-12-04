"""Operator endpoints (``operator`` scope, never a tenant's ``admin``).

``GET /admin/status``: the live workers (state, loaded models, current job), job counts
by status over all tenants, GPU and disk usage. It shows the whole deployment, so a
tenant's key, even with ``admin``, gets 403.
"""

from __future__ import annotations

import asyncio
import subprocess
from typing import Annotated

import psutil
from fastapi import APIRouter, Depends

from specivo_speech.api.auth import Principal, require_operator
from specivo_speech.api.schemas import AdminStatusResponse, DiskUsage, GpuInfo, JobStatusCount, WorkerStatus
from specivo_speech.core.settings import Settings, get_settings
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import jobs, workers

router = APIRouter(tags=["admin"])

# A worker counts as live when it was heard from within this many seconds.
LIVE_WORKER_SECS = 300.0


def _get_gpu_info() -> GpuInfo:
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
        if result.returncode == 0:
            return GpuInfo(available=True, info=result.stdout.strip())
        return GpuInfo(available=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return GpuInfo(available=False)


def _get_disk_usage(path: str) -> DiskUsage | None:
    try:
        usage = psutil.disk_usage(path)
        gb = 1024**3
        return DiskUsage(
            total_gb=round(usage.total / gb, 2),
            used_gb=round(usage.used / gb, 2),
            free_gb=round(usage.free / gb, 2),
            percent=usage.percent,
        )
    except (FileNotFoundError, PermissionError):
        return None


@router.get("/admin/status", response_model=AdminStatusResponse)
async def admin_status(
    _: Annotated[Principal, Depends(require_operator)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminStatusResponse:
    """Live workers, job counts by status, GPU and disk (operator scope)."""
    async with abegin() as conn:
        live = await conn.run_sync(workers.list_live, LIVE_WORKER_SECS)
        counts = await conn.run_sync(jobs.count_by_status)
    # nvidia-smi may take seconds and statvfs may block on a network mount: off the loop.
    gpu_info, disk_usage = await asyncio.gather(
        asyncio.to_thread(_get_gpu_info), asyncio.to_thread(_get_disk_usage, settings.disk_path())
    )
    return AdminStatusResponse(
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

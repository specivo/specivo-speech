"""Admin endpoints (admin scope).

``GET /admin/status`` carries what the unauthenticated ``GET /health`` used to show: the
daemon state, the current file, GPU and disk usage, and the queue and file counts.
"""

import asyncio
import subprocess
from typing import Annotated

import psutil
from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo_speech.api.auth import require_admin
from specivo_speech.api.database import get_db
from specivo_speech.api.models import (
    AdminStatusResponse,
    DiskUsage,
    File,
    FileStatusCount,
    GpuInfo,
    Queue,
    QueueSummary,
    Setting,
)

router = APIRouter(tags=["admin"], dependencies=[Depends(require_admin)])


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
async def admin_status(db: Annotated[AsyncSession, Depends(get_db)]) -> AdminStatusResponse:
    """Daemon state, current file, GPU, disk and queue and file counts (admin scope)."""
    settings_result = await db.execute(
        select(Setting).where(Setting.key.in_(["daemon_status", "models_loaded", "current_file_id"]))
    )
    settings_map: dict[str, str] = {row.key: row.value for row in settings_result.scalars()}

    daemon_status = settings_map.get("daemon_status", "unknown")
    models_loaded = settings_map.get("models_loaded", "false").lower() == "true"
    current_file_id = settings_map.get("current_file_id") or None

    queue_counts_result = await db.execute(select(Queue.status, func.count(Queue.id)).group_by(Queue.status))
    queue_summary = QueueSummary()
    for status_val, count in queue_counts_result:
        setattr(queue_summary, status_val.value, count)

    file_counts_result = await db.execute(select(File.status, func.count(File.id)).group_by(File.status))
    file_summary = FileStatusCount()
    for status_val, count in file_counts_result:
        setattr(file_summary, status_val.value, count)

    # nvidia-smi may take seconds and statvfs may block on a network mount: off the loop.
    gpu_info, disk_usage = await asyncio.gather(
        asyncio.to_thread(_get_gpu_info), asyncio.to_thread(_get_disk_usage, "/data")
    )
    return AdminStatusResponse(
        daemon_status=daemon_status,
        models_loaded=models_loaded,
        current_file_id=current_file_id,
        gpu_info=gpu_info,
        disk_usage=disk_usage,
        queue_summary=queue_summary,
        file_summary=file_summary,
    )

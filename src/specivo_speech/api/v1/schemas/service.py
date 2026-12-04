"""Models and the operator's deployment status."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from specivo_speech.api.v1.schemas.common import ResponseModel


class ModelResource(ResponseModel):
    id: str = Field(description="Pin it as `models.recognition`.")
    label: str
    engine: str
    languages: list[str] = Field(description="`multi` (any language) or the language codes it covers.")
    default_language: str | None
    default: bool = Field(description="The model a transcription runs when none is pinned.")
    available: bool = Field(description="False when its engine package is not installed.")
    capabilities: dict[str, bool] = Field(
        description="`word_timestamps`, `diarization`, `punctuation`, `raw_text`, `longform`, `streaming`, "
        "`cpu_feasible`, `recognize`; more are added."
    )


class ModelList(ResponseModel):
    """The models this deployment enables."""

    data: list[ModelResource]


class GpuInfo(ResponseModel):
    available: bool
    info: str | None = None


class DiskUsage(ResponseModel):
    total_gb: float
    used_gb: float
    free_gb: float
    percent: float


class JobStatusCount(ResponseModel):
    queued: int = 0
    running: int = 0
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0


class WorkerStatus(ResponseModel):
    id: uuid.UUID
    kind: str
    pool: str | None
    state: str
    models: list[str]
    current_job_id: uuid.UUID | None
    started_at: datetime
    heartbeat_at: datetime


class AdminStatus(ResponseModel):
    """The deployment: live workers, job counts of every tenant, GPU and disk. This shape is
    not final before the first release."""

    workers: list[WorkerStatus]
    jobs: JobStatusCount
    gpu_info: GpuInfo
    disk_usage: DiskUsage | None

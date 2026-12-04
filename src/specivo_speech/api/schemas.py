"""Request and response schemas of the API (Pydantic).

The ``/api/v1/files`` routes are the earlier service's interface kept over the new
schema: a "file" there is a transcription job with its uploaded input, and its ``id`` is
the job's id. The ``/v1`` API replaces them.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class FileUploadResponse(BaseModel):
    # The job's id: every /files/{id} route addresses the job.
    file_id: uuid.UUID
    input_file_id: uuid.UUID
    status: str
    original_name: str
    file_size_bytes: int
    client_ref: str | None


class JobError(BaseModel):
    """Why a job failed: a stable code and a fixed message (no server details)."""

    code: str
    message: str
    retryable: bool | None = None


class FileResponse(BaseModel):
    id: uuid.UUID
    input_file_id: uuid.UUID | None
    status: str
    stage: str | None
    original_name: str | None
    file_size_bytes: int | None
    language: str | None
    quality: str | None
    model: str | None
    diarize_method: str | None
    no_diarize: bool | None
    client_ref: str | None
    attempts: int
    max_attempts: int
    error: JobError | None
    transcript_id: uuid.UUID | None
    run_after: datetime
    # The claim's lease while running (each heartbeat extends it).
    lease_expires_at: datetime | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class JobEventResponse(BaseModel):
    id: int
    job_id: uuid.UUID
    at: datetime
    kind: str
    data: dict[str, Any] | None


class GpuInfo(BaseModel):
    available: bool
    info: str | None = None


class DiskUsage(BaseModel):
    total_gb: float
    used_gb: float
    free_gb: float
    percent: float


class LivenessResponse(BaseModel):
    status: str = "ok"


class JobStatusCount(BaseModel):
    queued: int = 0
    running: int = 0
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0


class WorkerStatus(BaseModel):
    id: uuid.UUID
    kind: str
    pool: str | None
    state: str
    models: list[str]
    current_job_id: uuid.UUID | None
    started_at: datetime
    heartbeat_at: datetime


class AdminStatusResponse(BaseModel):
    workers: list[WorkerStatus]
    jobs: JobStatusCount
    gpu_info: GpuInfo
    disk_usage: DiskUsage | None


class ModelInfo(BaseModel):
    id: str
    label: str
    engine: str
    languages: list[str]
    default_language: str | None
    diarization_methods: list[str]
    available: bool
    capabilities: dict[str, bool] = Field(default_factory=dict)


class ModelsListResponse(BaseModel):
    models: list[ModelInfo]
    diarization_methods: list[str]
    default_model: str

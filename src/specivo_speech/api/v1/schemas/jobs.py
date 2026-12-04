"""Jobs: one resource for every kind of work (transcriptions now; conversions and edits later)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from specivo_speech.api.v1.schemas.common import ClientRef, ListQuery, Metadata, Page
from specivo_speech.api.v1.schemas.transcriptions import (
    Diarization,
    ModelPins,
    Retention,
    WordTimings,
)


class JobType(StrEnum):
    TRANSCRIPTION = "transcription"
    CONVERSION = "conversion"
    EDIT = "edit"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TranscriptionSettings(BaseModel):
    """The request as it runs: every default filled in at submit."""

    model_config = ConfigDict(extra="forbid")

    language: str = Field(description="`auto` or the language code that runs.")
    models: ModelPins = Field(description="The resolved model of each stage.")
    word_timings: WordTimings
    diarization: Diarization
    retention: Retention


class JobResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transcript_id: uuid.UUID | None = Field(default=None, description="Transcriptions: the transcript.")


class JobError(BaseModel):
    """Why a job failed. The message is fixed per code; server details stay in the server log."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(
        description="`source_missing`, `unsupported_input`, `invalid_request`, `transcription_failed`, "
        "`worker_crashed`; more are added. Treat an unknown code as a failure without a retry hint.",
        examples=["unsupported_input"],
    )
    message: str
    stage: str | None = Field(default=None, description="The stage that failed, when known.")
    retryable: bool = Field(description="True when `POST /v1/jobs/{id}/retry` may succeed without a change.")


class JobWarning(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: str = Field(description="A documented code, e.g. `word_timings_unavailable`, `diarization_skipped`.")
    message: str


class JobResource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    type: JobType
    status: JobStatus
    stage: str | None = Field(description="The stage running now, or the last one that ran.")
    priority: int
    request: TranscriptionSettings
    input_file_id: uuid.UUID | None
    attempt: int = Field(description="Attempts spent so far (restarts and deploys spend none).")
    max_attempts: int
    cancel_requested: bool = Field(description="A cancel was asked for and the worker has not stopped yet.")
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    result: JobResult | None = Field(description="Set when `succeeded`.")
    error: JobError | None = Field(description="Set when `failed`.")
    warnings: list[JobWarning]
    client_ref: ClientRef | None
    metadata: Metadata | None


class JobEvent(BaseModel):
    """One step of a job's history. Never content: ids, codes, counts, durations."""

    model_config = ConfigDict(extra="forbid")

    id: int = Field(description="Increasing within the job.")
    at: datetime
    kind: str = Field(
        description="`created`, `claimed`, `transcribing`, `succeeded`, `retry_scheduled`, `failed`, "
        "`handed_back`, `lease_lost`, `retried`, `cancel_requested`, `cancelled`; more are added.",
    )
    data: dict[str, Any] | None


class JobList(Page[JobResource]):
    """A page of jobs."""


class JobEventList(Page[JobEvent]):
    """A page of a job's events, oldest first."""


class JobListQuery(ListQuery):
    """Filters of `GET /v1/jobs`; all optional, combined with AND."""

    type: JobType | None = None
    status: JobStatus | None = None
    client_ref: ClientRef | None = None
    created_after: datetime | None = Field(default=None, description="RFC 3339; exclusive.")
    created_before: datetime | None = Field(default=None, description="RFC 3339; exclusive.")

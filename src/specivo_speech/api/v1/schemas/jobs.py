"""Jobs: one resource for every kind of work (transcriptions, conversions, edits)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import AwareDatetime, Field

from specivo_speech.api.v1.schemas.common import (
    ClientRef,
    ListQuery,
    Metadata,
    Page,
    ResponseModel,
    open_string,
)
from specivo_speech.api.v1.schemas.conversions import ConversionSettings
from specivo_speech.api.v1.schemas.edits import DeletionReceipt, EditRange, EditSettings, EditVerification
from specivo_speech.api.v1.schemas.transcriptions import (
    RETENTION_SOURCE_TEXT,
    DiarizationMode,
    SourceRetention,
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


# What a client sees of a failed job (queue.failures, queue.recovery).
JOB_ERROR_CODES = (
    "source_missing",
    "transcript_missing",
    "retime_failed",
    "unsupported_input",
    "format_not_allowed",
    "no_audio_stream",
    "too_many_streams",
    "duration_too_long",
    "file_too_large",
    "media_limit_exceeded",
    "media_check_failed",
    "media_failed",
    "stream_not_found",
    "clip_out_of_range",
    "too_many_channels",
    "range_out_of_bounds",
    "range_too_short",
    "beep_too_high",
    "preset_unavailable",
    "handover_limit",
    "invalid_request",
    "model_not_installed",
    "transcription_failed",
    "worker_crashed",
    "unsupported_language",
    "no_speech",
    "alignment_unavailable",
    "diarization_unavailable",
    "stage_failed",
)
# A job's history (store job_events kinds).
EVENT_KINDS = (
    "created",
    "claimed",
    "succeeded",
    "retry_scheduled",
    "failed",
    "handed_back",
    "lease_lost",
    "retried",
    "cancel_requested",
    "cancelled",
    "preparing",
    "prepared",
    "handed_over",
    "stage_started",
    "stage_retry",
    "stage_finished",
    "stage_restored",
    "converting",
    "editing",
)
# Values of a job's `stage`: the media pool's `preparing`, then the adapter stages.
PIPELINE_STAGES = ("vad", "language_id", "recognition", "alignment", "diarization", "punctuation")
STAGES = ("preparing", "converting", "editing", *PIPELINE_STAGES)
STAGE_STATUSES = ("pending", "running", "ok", "skipped", "failed")
STAGE_REASONS = ("in_recognition", "not_requested", "not_needed", "unavailable", "failed")
WARNING_CODES = (
    "word_timings_unavailable",
    "diarization_unavailable",
    "alignment_unavailable",
    "alignment_failed",
    "diarization_failed",
    "punctuation_failed",
    "language_id_failed",
    "language_uncertain",
    "mixed_language_suspected",
    "languages_merged",
    "range_clamped",
    "source_in_use",
    "text_not_trimmed",
)


class ModelSettings(ResponseModel):
    recognition: str | None = Field(description="The model that runs (or ran) the recognition.")
    alignment: str | None = Field(default=None, description="The pinned aligner, when the request pinned one.")
    diarization: str | None = Field(default=None, description="The pinned diarizer, when the request pinned one.")
    recognition_by_language: dict[str, str] | None = Field(
        default=None,
        description="With detection: the languages routed to a recogniser other than `recognition`, and theirs "
        "(`recognition` takes every other language and detects the language). Added in 0.2.0.",
    )


class DiarizationSettings(ResponseModel):
    mode: DiarizationMode


class RetentionSettings(ResponseModel):
    source: SourceRetention = Field(description=RETENTION_SOURCE_TEXT)


class TranscriptionSettings(ResponseModel):
    """A transcription as it runs: every default filled in at submit."""

    language: str = Field(description="`auto` or the language code that runs.")
    language_candidates: list[str] | None = Field(
        default=None,
        description="The candidates detection may answer with, when the request gave them. Added in 0.2.0.",
    )
    code_switching: str | None = open_string(
        ("off", "segments"),
        "`segments` when each chunk's language is detected and routed on its own; absent for `off`. Added in 0.2.0.",
        default=None,
    )
    tier: str | None = open_string(("fast", "balanced", "accurate"), "The requested tier.", default=None)
    models: ModelSettings = Field(description="The resolved model of each stage.")
    word_timings: WordTimings
    diarization: DiarizationSettings
    retention: RetentionSettings
    processing: str | None = open_string(
        ("any", "local"),
        "The request's `processing` (`any` or `local`); absent on jobs submitted before 0.4.0. Added in 0.4.0.",
        default=None,
    )


class JobExpiry(ResponseModel):
    """How long what the job makes is kept, fixed when it was submitted (the tenant's periods,
    or the request's `retention.transcript_days`). Null: kept until deleted. Added in 0.2.0."""

    transcript_days: int | None = Field(default=None, description="The transcript, from when it is stored.")
    output_days: int | None = Field(
        default=None, description="A conversion's or an edit's output files, from when they are made."
    )
    job_days: int | None = Field(default=None, description="This job's record, from when the job ends.")


class JobRequest(ResponseModel):
    """The job's request, one member per job type (the member of the job's `type` is set)."""

    transcription: TranscriptionSettings | None = None
    conversion: ConversionSettings | None = Field(default=None, description="Conversions. Added in 0.2.0.")
    edit: EditSettings | None = Field(default=None, description="Edits. Added in 0.2.0.")
    expiry: JobExpiry | None = Field(
        default=None, description="Retention of what the job makes; absent on jobs submitted before 0.2.0."
    )


class JobOutput(ResponseModel):
    """One output file of a conversion or an edit and what it holds. Added in 0.2.0."""

    file_id: uuid.UUID
    channel: int | None = Field(
        default=None, description="With `channels: split`: the source channel it holds, from 0; else null."
    )
    container: str = open_string(("webm", "ogg", "m4a", "flac", "mp3", "wav"), "The output's container.")
    codec: str = open_string(("opus", "aac", "flac", "mp3", "pcm_s16le"), "The output's codec, as a probe names it.")
    sample_rate: int
    channels: int
    bitrate_kbps: int | None = Field(default=None, description="The target bit rate of a lossy codec.")
    duration_ms: int | None = Field(description="Decoded from the output itself when it was checked.")


class TimeMapSpan(ResponseModel):
    kind: str = open_string(
        ("keep", "cut", "silence", "beep"),
        "`keep`: the source's audio is in the output; `silence` (edits): digital silence of the same length; "
        "`beep` (edits): a tone of the same length; `cut`: not in the output (`out_start_ms` = `out_end_ms`). "
        "Treat an unknown kind like `keep` when its output length equals its source length, else like `cut`.",
    )
    src_start_ms: int
    src_end_ms: int
    out_start_ms: int
    out_end_ms: int


class TimeMap(ResponseModel):
    """Where a moment of the source is in the output (`format: speech-time-map`, version 1; JSON
    Schema `schemas/speech-time-map-1.json`). Spans follow the source in order without gaps: a time
    `t` in a `keep`, `silence` or `beep` span maps to `out_start_ms + (t - src_start_ms)`, in a `cut`
    span to `out_start_ms`. Added in 0.2.0."""

    format: str = open_string(("speech-time-map",), "The time map's format.")
    version: int
    job_id: uuid.UUID
    source_file_id: uuid.UUID | None
    output_file_id: uuid.UUID | None = Field(
        default=None,
        description="The output the map is for, when the job wrote one output; null with several "
        "(`channels: split`), which share it.",
    )
    source_duration_ms: int | None = Field(description="Null when the source's duration is not known.")
    output_duration_ms: int
    identity: bool = Field(description="True when no time moved: every source time maps to itself.")
    spans: list[TimeMapSpan]
    job_ids: list[uuid.UUID] | None = Field(
        default=None,
        description="Only in a composed map (`GET /v1/edits/{id}/time-map?relative_to=`): the jobs whose maps it is "
        "made of, from `source_file_id` onwards; the last is `job_id`. Added in 0.3.0.",
    )


class RemoteUsage(ResponseModel):
    """What a transcription sent to one remote engine (added in 0.4.0)."""

    vendor: str
    model: str = Field(description="The catalogue id of the remote model.")
    calls: int = Field(
        ge=0,
        description="Calls that sent audio to the vendor, over every attempt of the job: one per chunk, retries "
        "and failed calls included.",
    )
    failed_calls: int = Field(
        default=0,
        ge=0,
        description="Of `calls`, those that failed after the audio was sent (a timeout, a broken connection, an "
        "error answer or one that could not be read); the vendor may still bill them.",
    )
    audio_ms: int = Field(
        ge=0,
        description="Audio in milliseconds: what the vendor billed for a call that succeeded (at most a little over "
        "the chunk), what was sent for a failed one.",
    )
    cost_micros: int | None = Field(
        default=None,
        description="Millionths of `currency`: the vendor's figures, else estimates (`cost_estimated`), for the calls "
        "that succeeded; failed calls carry no cost. Null when no cost is known.",
    )
    currency: str | None = None
    cost_estimated: bool = False


class JobResult(ResponseModel):
    transcript_id: uuid.UUID | None = Field(default=None, description="Transcriptions: the transcript.")
    transcript_expires_at: datetime | None = Field(
        default=None,
        description="Transcriptions, and since 0.4.0 edits with `retime_transcript_id`: when retention deletes the "
        "transcript (`request.expiry.transcript_days` after "
        "it was stored; then `GET /v1/transcripts/{id}` answers 410 `transcript_expired`). Null when the transcript "
        "is kept until deleted, or is already gone. Added in 0.3.0.",
    )
    remote_usage: list[RemoteUsage] | None = Field(
        default=None,
        description="Transcriptions that ran a stage on a remote engine: per vendor and model, the calls, the audio "
        "sent and the cost. Absent when nothing left the deployment. Added in 0.4.0.",
    )
    output_file_ids: list[uuid.UUID] | None = Field(
        default=None,
        description="Conversions: the output files (`role: converted`), one, or one per channel in channel order "
        "with `channels: split`. Edits: the same with `role: edited` (several since 0.4.0). Added in 0.2.0.",
    )
    outputs: list[JobOutput] | None = Field(
        default=None,
        description="Conversions and edits: each output's format, in the order of `output_file_ids`. Added in 0.2.0.",
    )
    time_map: TimeMap | None = Field(
        default=None, description="Conversions and edits: the source's timeline on the outputs'. Added in 0.2.0."
    )
    applied: list[EditRange] | None = Field(
        default=None,
        description="Edits: the ranges as they ran, sorted, after merging, clamping and padding. Added in 0.2.0.",
    )
    verification: EditVerification | None = Field(
        default=None, description="Edits: what the check of the output measured. Added in 0.2.0."
    )
    source_deleted: bool | None = Field(
        default=None, description="Edits: the input was deleted (`delete_source`). Added in 0.2.0."
    )
    deletion_receipt: DeletionReceipt | None = Field(
        default=None, description="Edits with `delete_source`: what was deleted. Added in 0.2.0."
    )
    retimed_transcript_id: uuid.UUID | None = Field(
        default=None,
        description="Edits with `retime_transcript_id`: the new transcript, on the output's timeline; null without "
        "the option. Added in 0.4.0.",
    )


class JobError(ResponseModel):
    """Why a job failed. The message is fixed per code; server details stay in the server log."""

    code: str = open_string(JOB_ERROR_CODES, "Why it failed.", examples=["unsupported_input"])
    message: str
    stage: str | None = open_string(
        STAGES,
        "The stage that failed, when known. Null for a failure outside a stage (a model that could not "
        "be loaded, storing the result).",
        default=None,
    )
    retryable: bool = Field(description="True when `POST /v1/jobs/{id}/retry` may succeed without a change.")


class JobWarning(ResponseModel):
    code: str = open_string(WARNING_CODES, "What was not as asked.")
    stage: str | None = None
    message: str
    language: str | None = Field(default=None, description="The language it concerns. Added in 0.2.0.")
    languages: list[str] | None = Field(
        default=None,
        description="The languages it concerns (`mixed_language_suspected`, `languages_merged`). Added in 0.2.0.",
    )
    segments: int | None = Field(default=None, description="How many segments it concerns. Added in 0.2.0.")
    segment_ids: list[int] | None = Field(
        default=None,
        description="The segments it concerns, by id in the job's transcript (`text_not_trimmed`). Added in 0.4.0.",
    )


class JobStage(ResponseModel):
    """One stage of a transcription as the job runs it, in the order they run."""

    stage: str = open_string(PIPELINE_STAGES, "The stage.")
    status: str = open_string(
        STAGE_STATUSES, "`pending` (not reached), `running`, `ok`, `skipped` (see `reason`) or `failed`."
    )
    reason: str | None = open_string(
        STAGE_REASONS,
        "Why it was skipped or failed: `in_recognition` (the recogniser did it), `not_requested`, `not_needed`, "
        "`unavailable` (no model can), `failed` (a preferred stage that failed; the job went on with a warning).",
        default=None,
    )
    model: str | None = Field(default=None, description="The model that runs it, when the stage has one.")
    progress: float | None = Field(default=None, ge=0, le=1, description="0 to 1 while it runs; 1 when `ok`.")
    tries: int = Field(default=0, description="Tries in this attempt (a transient failure is retried in place).")
    duration_ms: int | None = Field(default=None, description="How long it ran, once it ended.")
    restored: bool = Field(
        default=False, description="Its output came from a checkpoint of an earlier attempt of the same job."
    )


class JobResource(ResponseModel):
    id: uuid.UUID
    type: str = open_string(JobType, "`transcription`, `conversion` or `edit` (both added in 0.2.0).")
    status: JobStatus
    stage: str | None = open_string(
        STAGES,
        "The stage running now: a transcription's `preparing` in the media pool, then a pipeline stage; a "
        "conversion's `converting`, an edit's `editing` (both added in 0.2.0). Null while the job is queued, "
        "between two stages, and after it ended (see `stages` for what ran).",
    )
    progress: float | None = Field(
        default=None, ge=0, le=1, description="Overall progress of the transcription stages, 0 to 1; null before."
    )
    stages: list[JobStage] = Field(
        default_factory=list,
        description="The transcription stages of the current attempt with their status (empty until the "
        "inference worker plans them; cleared by a retry).",
    )
    priority: int
    request: JobRequest
    plan: dict[str, Any] | None = Field(
        default=None,
        description="Transcriptions: the model of each stage as the planner chose it at submit, with the reason "
        "(`stages.<stage>`: `status` `planned`, `in_recognition`, `unavailable`, `not_requested` or `not_needed`; "
        "`model`; `models`: for the alignment the aligner of every language, for the recognition only the "
        "languages routed to another recogniser than `model`; `rule`: `pin`, `deployment[<n>]`, `tier`, "
        "`tier:nearest`, `coverage`, `recognizer` (the detector is the recogniser), `default`). Added in 0.2.0: "
        "the `language_id` stage, and `candidates` and `code_switching` when the request gave them. Added in 0.4.0: "
        "`pool`, the inference pool that runs the job. The shape "
        "may grow inside `/v1`.",
    )
    input_file_id: uuid.UUID | None
    attempt: int = Field(description="Attempts spent so far (restarts and deploys spend none).")
    max_attempts: int
    cancel_requested: bool = Field(
        description="A cancel was asked for while the job ran. The worker stops at its next safe point and the "
        "job ends `cancelled`; a job already storing its result may still end `succeeded` with this set."
    )
    created_at: datetime = Field(
        description="When the job was created: the time inside its id (UUID v7, whole milliseconds). "
        "`created_after` and `created_before` compare it."
    )
    started_at: datetime | None
    finished_at: datetime | None
    expires_at: datetime | None = Field(
        default=None,
        description="When the job's record is deleted (`request.expiry.job_days` after `finished_at`; then 404). "
        "Null while the job is open, and when it is kept until deleted. A record whose transcript is still kept "
        "stays until the transcript goes. Added in 0.2.0.",
    )
    result: JobResult | None = Field(description="Set when `succeeded`.")
    error: JobError | None = Field(description="Set when `failed`.")
    warnings: list[JobWarning]
    client_ref: ClientRef | None
    metadata: Metadata | None
    webhook_endpoint_id: uuid.UUID | None = Field(
        default=None,
        description="The webhook endpoint the job's events go to, as the request named it (null: the tenant's "
        "default, else every endpoint). Added in 0.3.0.",
    )


class JobEvent(ResponseModel):
    """One step of a job's history. Never content: ids, codes, counts, durations."""

    id: int = Field(description="Increasing within the job; pass the last one as `after_id`.")
    at: datetime
    kind: str = open_string(EVENT_KINDS, "What happened.")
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
    created_after: AwareDatetime | None = Field(
        default=None,
        description="RFC 3339 with a time zone offset (`Z` or `+07:00`), exclusive. Compared with the "
        "job's `created_at`, which is the time inside its id (UUID v7, whole milliseconds); a bound with "
        "finer digits is compared exactly.",
    )
    created_before: AwareDatetime | None = Field(
        default=None, description="RFC 3339 with a time zone offset, exclusive; compared like `created_after`."
    )


class JobEventQuery(ListQuery):
    """Paging of a job's history: `after_id` reads on from an event already seen."""

    after_id: int | None = Field(
        default=None, ge=0, description="Only events after this id (the last `id` you have). Used without `cursor`."
    )

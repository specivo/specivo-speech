"""``POST /v1/edits``: the request, and the edit as a job shows it. Added in 0.2.0.

Options and range rules are ``core.edits``. Unknown fields are refused with
``422 invalid_params`` like everywhere in ``/v1``; ranges of different actions that
overlap, a range that starts after the end of a recording whose length is known, and a
range too short to verify in the output's codec are ``422 invalid_ranges``.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import Field
from pydantic.json_schema import SkipJsonSchema

from specivo_speech.api.v1.schemas.common import (
    ClientRef,
    Metadata,
    RequestModel,
    ResponseModel,
    WebhookEndpointId,
    no_default,
    open_string,
)
from specivo_speech.api.v1.schemas.output_formats import FORMAT_TEXT, CustomFormat, CustomFormatSettings
from specivo_speech.core import edits
from specivo_speech.core.conversions import MAX_STREAM_INDEX, Channels, Container
from specivo_speech.core.edits import Action
from specivo_speech.core.output_formats import CUSTOM

ACTION_TEXT = (
    "`silence` (default): the range becomes digital silence, the length is kept. `beep`: the range becomes a "
    "tone, the length is kept. `cut`: the range is removed; everything after it moves earlier."
)
CHANNELS_TEXT = (
    "`keep` (default): the source's channels, at most 2 for a lossy codec and 8 for a lossless one. `mono`: mixed down "
    "to one. `split` (added in 0.4.0): one mono output per channel of the stream (at most 8, else the job fails with "
    "`too_many_channels`), in channel order. The same ranges are applied to every channel, each output is checked on "
    "its own, and when one fails its check the job fails without any output."
)
OUTPUT_TEXT = (
    "The output's format: `same` (default) keeps the source's codec where the service encodes it (Opus: "
    "`playback` in WebM from Matroska or WebM, else Ogg; AAC: `playback-aac`) and is lossless `archive` FLAC "
    "for anything else; or a conversion preset (`playback`, `playback-aac`, `recognition`, `archive`). A preset "
    "name, or an object with `preset`, `container` (`playback` only) and `channels` (`keep`, the default, `mono` or, "
    "since 0.4.0, `split`; recognition audio is mono), or since 0.4.0 one with `format` and `channels`. "
    "Opus is written in VoIP mode. The output is audio only."
)
PAD_TEXT = (
    f"0 to {edits.MAX_PAD_MS}, default 0. Widens every range on both sides, never past the recording's ends and "
    "never into a range of another action (they meet halfway). Word timings are not exact: when ranges come "
    "from word times, send 100 to 200."
)
FADE_TEXT = (
    f"0 to {edits.MAX_FADE_MS}, default {edits.DEFAULT_FADE_MS}. The kept audio fades out before an edited range "
    "and back in after it (also at a cut's join), so the edit does not click and the range itself is edited "
    "from its first sample to its last; a beep's tone fades in and out inside its range."
)
DELETE_SOURCE_TEXT = (
    "Default false. True: once the output passed its checks, the input file is deleted in the same step as the "
    "job succeeds, with every file that holds its audio (its recognition audio, its conversions); the edit's own "
    "output stays. Only for an uploaded file (`role: source`), else 422 `invalid_params`. "
    "`result.deletion_receipt` says what went. When another queued or running job reads one of those files, "
    "nothing is deleted: `result.source_deleted` is false and the job has the warning `source_in_use`. With "
    "`retime_transcript_id` that transcript is deleted too, or kept with the file; other transcripts of the file stay."
)
RETIME_TEXT = (
    "A transcript of this file (its `source.timeline.file_id`). The job then also makes a new transcript, on the "
    "output's timeline and without what was said in the edited ranges (`result.retimed_transcript_id`); the given one "
    "does not change. A word that overlaps an applied range at all is removed. A segment that a range touches, or may "
    "touch, and whose words have no usable times is kept whole: it gets the flag `edited_range_overlap` and the job "
    "the warning `text_not_trimmed`. An unknown or deleted transcript, or one of another file, or a `stream` other "
    "than 0: 422 `invalid_params`; "
    "larger than 32 MB of JSON, or than the deployment reads: 413 `too_large`. With `channels: split` there is one new "
    "transcript: the outputs share their timeline, its `source.timeline.file_id` names the first, and it is "
    "taken here and in `operations[].transcript_id` for every one of them. Added in 0.4.0."
)


SEGMENTS_TEXT = (
    "Instead of `start_ms` and `end_ms` (added in 0.3.0): segment ids (`segments[].id`) of the service's "
    "transcript `transcript_id`, which must be a transcript of this file (its `source.timeline.file_id`). Each "
    "segment's `start_ms` to `end_ms` becomes a range of this operation's action, taken when the edit is "
    "submitted; `pad_ms` widens them like any range. 1 to 1000 ids; 1000 ranges at most in all."
)


class EditOperation(RequestModel):
    """One range of the source, in milliseconds of the file given; or (since 0.3.0) segments
    of a transcript of it."""

    action: Action = Field(default=Action.SILENCE, description=ACTION_TEXT)
    start_ms: Annotated[int, Field(ge=0, le=edits.MAX_MS - 1)] | SkipJsonSchema[None] = Field(
        default=None, description="Start, inclusive. Required without `segment_ids`.", json_schema_extra=no_default
    )
    end_ms: Annotated[int, Field(ge=1, le=edits.MAX_MS)] | SkipJsonSchema[None] = Field(
        default=None,
        description="End, exclusive; after `start_ms`. Required without `segment_ids`.",
        json_schema_extra=no_default,
    )
    segment_ids: list[Annotated[int, Field(ge=0)]] | None = Field(
        default=None, min_length=1, max_length=edits.MAX_OPERATIONS, description=SEGMENTS_TEXT
    )
    transcript_id: uuid.UUID | None = Field(
        default=None, description="With `segment_ids`: the transcript they are of. Added in 0.3.0."
    )


class BeepOptions(RequestModel):
    frequency_hz: int = Field(default=edits.DEFAULT_BEEP_HZ, ge=edits.MIN_BEEP_HZ, le=edits.MAX_BEEP_HZ)
    level_db: int = Field(
        default=edits.DEFAULT_BEEP_DB, ge=edits.MIN_BEEP_DB, le=edits.MAX_BEEP_DB, description="Peak level, dBFS."
    )


class EditOutput(RequestModel):
    preset: str = open_string(edits.OUTPUT_PRESETS, OUTPUT_TEXT, default=edits.SAME)
    format: CustomFormat | None = Field(
        default=None, description=FORMAT_TEXT + " Not next to a `preset`, `same` included."
    )
    container: Container | None = Field(default=None, description="`playback` only: `webm` (default) or `ogg`.")
    channels: Channels | None = Field(default=None, description=CHANNELS_TEXT)


class EditOptions(RequestModel):
    operations: list[EditOperation] = Field(
        min_length=1, max_length=edits.MAX_OPERATIONS, description="1 to 1000 ranges, in any order."
    )
    pad_ms: int = Field(default=0, ge=0, le=edits.MAX_PAD_MS, description=PAD_TEXT)
    fade_ms: int = Field(default=edits.DEFAULT_FADE_MS, ge=0, le=edits.MAX_FADE_MS, description=FADE_TEXT)
    beep: BeepOptions | None = Field(default=None, description="The tone of `beep` ranges: 1000 Hz at -18 dBFS.")
    output: str | EditOutput = Field(default=edits.SAME, description=OUTPUT_TEXT)
    stream: int = Field(
        default=0, ge=0, le=MAX_STREAM_INDEX, description="Which audio stream, counting audio streams only, from 0."
    )
    delete_source: bool = Field(default=False, description=DELETE_SOURCE_TEXT)
    retime_transcript_id: uuid.UUID | None = Field(default=None, description=RETIME_TEXT)
    priority: int = Field(
        default=5,
        ge=0,
        le=9,
        description="0 to 9; higher runs first. Above the tenant's `max_priority`: 422 `priority_not_allowed`.",
    )
    client_ref: ClientRef | None = None
    metadata: Metadata | None = None
    webhook_endpoint_id: WebhookEndpointId | None = None


class EditRequest(EditOptions):
    """`application/json` body: the media is a file uploaded before (`POST /v1/files`)."""

    file_id: uuid.UUID = Field(
        description="A `ready` file of the caller's tenant (else 404, or 409 `file_not_ready`). Ranges are on "
        "its timeline."
    )


class EditRange(ResponseModel):
    action: str = open_string(Action, ACTION_TEXT)
    start_ms: int
    end_ms: int


class EditSegments(ResponseModel):
    """An operation by transcript segment, as submitted. Added in 0.3.0."""

    action: str = open_string(Action, ACTION_TEXT)
    transcript_id: uuid.UUID
    segment_ids: list[int]


class EditBeep(ResponseModel):
    frequency_hz: int
    level_db: int


class EditOutputSettings(ResponseModel):
    preset: str = open_string(
        (*edits.OUTPUT_PRESETS, CUSTOM), OUTPUT_TEXT + " `custom`: the `format` (added in 0.4.0)."
    )
    format: CustomFormatSettings | None = Field(
        default=None, description="The custom format, with `preset: custom`. Added in 0.4.0."
    )
    container: str | None = open_string(Container, "`playback`: the container asked for.", default=None)
    channels: str | None = open_string(Channels, "The channels asked for; null: the default.", default=None)


class EditSettings(ResponseModel):
    """An edit as submitted: every default filled in. Added in 0.2.0."""

    operations: list[EditRange] = Field(
        description="The ranges as given, then those of the segment operations, taken from their transcripts "
        "at submission (see `result.applied` for what ran)."
    )
    segments: list[EditSegments] | None = Field(
        default=None, description="The operations by transcript segment, when there were any. Added in 0.3.0."
    )
    pad_ms: int
    fade_ms: int
    beep: EditBeep
    output: EditOutputSettings
    stream: int
    delete_source: bool
    retime_transcript_id: uuid.UUID | None = Field(
        default=None, description="The transcript to carry onto the output's timeline, as submitted. Added in 0.4.0."
    )


class EditVerification(ResponseModel):
    """What the check of the output measured; with several outputs (`channels: split`) each was checked on its own and
    this is the worst of them. Added in 0.2.0."""

    silence_max_dbfs: float = Field(description="The threshold: no sample of a silenced window peaks above it.")
    silence_peak_dbfs: float | None = Field(
        description="The highest peak found in any silenced window; null for digital silence or no such range."
    )
    beep_min_tone_share: float | None = Field(
        description="The smallest share of a beep window's energy at the tone's frequency; null without beeps."
    )
    expected_duration_ms: int = Field(description="The source's decoded length less the cuts.")
    decoded_duration_ms: int = Field(description="The output's decoded length.")


class DeletionReceipt(ResponseModel):
    """What a deletion removed. Added in 0.2.0. Every deletion writes one: the audit record
    of what went, why, and who asked."""

    id: uuid.UUID
    cause: str = open_string(
        ("api", "delete_source", "retention", "job_delete", "expiry", "purge"),
        "`api`: `DELETE /v1/files/{id}` or `DELETE /v1/transcripts/{id}`; `delete_source`: an edit; "
        "`retention`: a job's `retention.source: delete_on_success`; `job_delete`: `DELETE /v1/jobs/{id}` "
        "(its outputs; since 0.4.0 its transcript too, on a receipt of its own); `expiry`: the housekeeper, at the "
        "expiry (`expires_at`) of files, transcripts or job records; `purge`: the tenant's purge by the operator.",
    )
    file_ids: list[uuid.UUID] = Field(
        description="The files marked deleted: the one asked for first, then those that held the same audio."
    )
    key_id: uuid.UUID | None = Field(description="The key that asked, when a request did.")
    job_id: uuid.UUID | None = Field(description="The job that deleted them, or whose outputs or transcript they were.")
    blobs: int = Field(description="Stored contents to remove.")
    blobs_removed: int = Field(
        description="Removed when the receipt was completed; fewer than `blobs`: the rest is removed by the "
        "blob sweep within `BLOB_ORPHAN_GRACE_SECS` (no live file refers to it)."
    )
    deleted_at: datetime = Field(description="When the files were marked deleted.")
    completed_at: datetime | None = Field(description="When the blob removal ended; null while it runs.")
    transcript_ids: list[uuid.UUID] = Field(
        default_factory=list, description="The transcripts deleted (their rows stay as tombstones while the job does)."
    )
    job_ids: list[uuid.UUID] = Field(default_factory=list, description="The job records deleted by expiry.")
    counts: dict[str, int] | None = Field(
        default=None, description="A purge: the rows deleted, by kind. Null for every other cause."
    )
    expires_at: datetime | None = Field(
        default=None,
        description="When the receipt itself is deleted (the deployment's `RETENTION_RECEIPT_DAYS` after "
        "`deleted_at`); null: kept until deleted. Added in 0.2.0.",
    )


class TimeMapQuery(RequestModel):
    """`GET /v1/edits/{id}/time-map`. Added in 0.3.0."""

    relative_to: uuid.UUID | None = Field(
        default=None,
        description="A file this edit's input was made from by earlier conversions and edits (the input itself "
        "too): the map from that file's timeline onto this edit's output, composed from each step's map. "
        "422 `invalid_params` when the service has no record of such a chain (an upload is where a chain "
        "starts; a job record deleted by retention or `DELETE /v1/jobs/{id}` ends it).",
    )

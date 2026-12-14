"""``POST /v1/conversions``: the request, and the conversion as a job shows it. Added in 0.2.0.

Presets and options are ``core.conversions``. Unknown fields are refused with
``422 invalid_params`` like everywhere in ``/v1``; so is a combination the preset does
not take (a `container` for anything but `playback`, `loudness: speech` for a lossless output,
`channels: keep` for recognition audio, a clip shorter than 100 ms).
"""

from __future__ import annotations

import uuid

from pydantic import Field

from specivo_speech.api.v1.schemas.common import (
    ClientRef,
    Metadata,
    RequestModel,
    ResponseModel,
    WebhookEndpointId,
    not_null,
    open_string,
)
from specivo_speech.api.v1.schemas.output_formats import FORMAT_TEXT, CustomFormat, CustomFormatSettings
from specivo_speech.api.v1.schemas.transcriptions import RETENTION_SOURCE_TEXT, SourceOnlyRetention, SourceRetention
from specivo_speech.core.conversions import (
    MAX_CLIP_MS,
    MAX_STREAM_INDEX,
    MIN_CLIP_MS,
    Channels,
    Container,
    Loudness,
    Preset,
)
from specivo_speech.core.output_formats import CUSTOM

PRESET_TEXT = (
    "`playback`: Opus, 32 kbit/s per channel, 48 kHz, mono, in WebM (`container: ogg` for Ogg). "
    "`playback-aac`: AAC-LC, 64 kbit/s per channel, 44.1 kHz, mono, in M4A with the index at the front. "
    "`recognition`: FLAC, 16 kHz, mono, 16 bit (what the recognisers take). `archive`: FLAC at the "
    "source's sample rate (at most 192 kHz; 48 kHz when the source states none) and channels (at most 8)."
)
CHANNELS_TEXT = (
    "`mono` (default except for `archive`): mixed down to one channel. `keep` (default for `archive`): the "
    "source's channels, at most 2 for the playback presets and lossy formats (more are mixed down to stereo) and 8 "
    "for the archive and lossless formats; not for `recognition`. `split`: one mono output per channel of the stream "
    "(at most 8), in channel order, for two-channel call recordings."
)
LOUDNESS_TEXT = (
    "`none` (default). `speech`: single-pass EBU R128 normalisation to about -16 LUFS (true peak -1.5 dBTP); "
    "the playback presets and, since 0.4.0, the lossy formats (`opus`, `aac`, `mp3`) only."
)
CLIP_TEXT = (
    "A clip of the stream, in milliseconds of the source as a player counts them. `start_ms` from 0, "
    "`end_ms` at least 100 ms after it; a clip past the end of the recording ends with it, one that "
    "starts after it fails the job (`clip_out_of_range`). The job's `result.time_map` says where the clip lies."
)


class ConversionOptions(RequestModel):
    """What to make of the file."""

    preset: Preset | None = Field(
        default=None,
        description=PRESET_TEXT + " Required without a `format`, and refused next to one.",
        json_schema_extra=not_null,
    )
    format: CustomFormat | None = Field(default=None, description=FORMAT_TEXT)
    container: Container | None = Field(
        default=None, description="`playback` only: `webm` (default) or `ogg`; the codec is Opus either way."
    )
    channels: Channels | None = Field(default=None, description=CHANNELS_TEXT)
    loudness: Loudness = Field(default=Loudness.NONE, description=LOUDNESS_TEXT)
    stream: int = Field(
        default=0,
        ge=0,
        le=MAX_STREAM_INDEX,
        description="Which audio stream, counting audio streams only, from 0 (see the file's `media.audio_streams`). "
        "A stream the file does not have: 422 when the file was probed before, else the job fails "
        "(`stream_not_found`).",
    )
    start_ms: int | None = Field(default=None, ge=0, le=MAX_CLIP_MS, description=CLIP_TEXT)
    end_ms: int | None = Field(default=None, ge=MIN_CLIP_MS, le=MAX_CLIP_MS, description=CLIP_TEXT)
    priority: int = Field(
        default=5,
        ge=0,
        le=9,
        description="0 to 9; higher runs first. Above the tenant's `max_priority`: 422 `priority_not_allowed`.",
    )
    retention: SourceOnlyRetention | None = None
    client_ref: ClientRef | None = None
    metadata: Metadata | None = None
    webhook_endpoint_id: WebhookEndpointId | None = None


class ConversionRequest(ConversionOptions):
    """`application/json` body: the media is a file uploaded before (`POST /v1/files`)."""

    file_id: uuid.UUID = Field(description="A `ready` file of the caller's tenant (else 404, or 409 `file_not_ready`).")


class ConversionRetention(ResponseModel):
    source: SourceRetention = Field(description=RETENTION_SOURCE_TEXT)


class ConversionSettings(ResponseModel):
    """A conversion as it runs: every default filled in at submit. Added in 0.2.0."""

    preset: str = open_string((*Preset, CUSTOM), PRESET_TEXT + " `custom`: the `format` (added in 0.4.0).")
    format: CustomFormatSettings | None = Field(
        default=None, description="The custom format, with `preset: custom`. Added in 0.4.0."
    )
    container: str | None = open_string(Container, "`playback`: the container; null for anything else.")
    channels: str = open_string(Channels, CHANNELS_TEXT)
    loudness: str = open_string(Loudness, LOUDNESS_TEXT)
    stream: int
    start_ms: int | None
    end_ms: int | None
    retention: ConversionRetention

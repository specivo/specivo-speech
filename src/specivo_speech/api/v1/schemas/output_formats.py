"""A custom output format in a request and in an answer: conversions and edits share it. Added in
0.4.0. The combinations are ``core.output_formats.CODECS``; one that is not there is
``422 invalid_params`` with the values that are.
"""

from __future__ import annotations

from pydantic import Field

from specivo_speech.api.v1.schemas.common import RequestModel, ResponseModel, open_string
from specivo_speech.core.output_formats import CODECS, Codec, FormatContainer


def _rates() -> str:
    """The table in words, from the code."""
    parts = []
    for codec, spec in CODECS.items():
        if spec.kbps_per_channel is None:
            parts.append(f"`{codec}`: {', '.join(str(rate) for rate in spec.rates)} Hz")
        else:
            rates = (f"{rate} Hz: {', '.join(map(str, r.bitrates_kbps))}" for rate, r in spec.rates.items())
            parts.append(f"`{codec}`: {'; '.join(rates)}")
    return ". ".join(parts)


CODEC_TEXT = (
    "`opus`, `aac` (AAC-LC), `mp3` (constant bit rate), `flac` (lossless; 16 bit from a source of 16 bits, else 24) "
    "or `pcm_s16le` (uncompressed, 16 bit)."
)
CONTAINER_TEXT = (
    "`opus`: `webm` (default) or `ogg`. The others have one: `aac` in `m4a`, `mp3` in `mp3`, `flac` in `flac`, "
    "`pcm_s16le` in `wav`."
)
SAMPLE_RATE_TEXT = (
    "In Hz. Default: 48000 for `opus`, 44100 for `aac` and `mp3`, the source's rate for `flac` and `pcm_s16le` (at "
    "most 192000; 48000 when the source states none). An Opus file always plays at 48000 Hz and its result says so: "
    "here it is the rate the audio is encoded at, which bounds its band."
)
BITRATE_TEXT = (
    "In kbit/s, of all channels of an output together. Default: per channel 32 for `opus`, 64 for `aac` and `mp3`. "
    "Not for `flac` and `pcm_s16le`. Allowed, by sample rate, for one channel and for two: " + _rates() + "."
)
FORMAT_TEXT = (
    "A format of your own instead of a preset: a `codec` and, when the defaults do not fit, its `container`, "
    "`sample_rate` and `bitrate_kbps`. How many channels an output has is said by `channels` alone: `mono` and "
    "`split` write one, `keep` the source's, at most 2 for `opus`, `aac` and `mp3` and 8 for `flac` and `pcm_s16le`. "
    "A value the table does not have: 422 `invalid_params` with the allowed ones. `GET /v1/capabilities` "
    "lists every combination in `conversion_formats`. Added in 0.4.0."
)


class CustomFormat(RequestModel):
    """One custom output format. Added in 0.4.0."""

    codec: Codec = Field(description=CODEC_TEXT)
    container: FormatContainer | None = Field(default=None, description=CONTAINER_TEXT)
    sample_rate: int | None = Field(default=None, ge=1, description=SAMPLE_RATE_TEXT)
    bitrate_kbps: int | None = Field(default=None, ge=1, description=BITRATE_TEXT)


class CustomFormatSettings(ResponseModel):
    """The custom format as it runs. Added in 0.4.0."""

    codec: str = open_string(Codec, CODEC_TEXT)
    container: str = open_string(FormatContainer, CONTAINER_TEXT)
    sample_rate: int | None = Field(description="In Hz; null: the source's (`flac` and `pcm_s16le`).")
    bitrate_kbps: int | None = Field(
        description="In kbit/s, of all channels; null: the codec's default per channel, or a lossless codec."
    )


class FormatRate(ResponseModel):
    """What a codec takes at one sample rate. Added in 0.4.0."""

    sample_rate: int
    bitrates_kbps: list[int] = Field(description="The bit rates allowed, of all channels; empty for a lossless codec.")


class FormatInfo(ResponseModel):
    """A custom output format and whether the media workers can write it. Added in 0.4.0."""

    codec: str = open_string(Codec, CODEC_TEXT)
    container: str = open_string(FormatContainer, "The container.")
    sample_rates: list[FormatRate]
    default_sample_rate: int | None = Field(description="Null: the source's.")
    default_kbps_per_channel: int | None = Field(description="Null: a lossless codec.")
    status: str = open_string(
        ("available", "unavailable", "unknown"),
        "`available`: every running media worker that checked its ffmpeg can write it. `unavailable`: one of them "
        "lacks the encoder or the container format, or is of a release before 0.4.0; a conversion or edit that asks "
        "for it is refused with `preset_unavailable`. `unknown`: no running media worker has checked yet; a job "
        "waits for one.",
    )

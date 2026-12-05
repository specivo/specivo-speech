"""``POST /v1/recognize``: a short phrase in, its text out, nothing stored. Added in 0.2.0.

The realtime worker serves it (``specivo_speech.realtime``); the API process only
documents it, so the one ``/v1`` document describes everything a client can call.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints

from specivo_speech.api.v1.schemas.common import LANGUAGE_PATTERN, RequestModel, ResponseModel
from specivo_speech.registry.catalogue import ID_PATTERN

# The audio content types the body may have (and their common aliases).
AUDIO_TYPES = (
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/vnd.wave",
    "audio/mpeg",
    "audio/mp3",
    "audio/ogg",
    "audio/opus",
    "audio/flac",
    "audio/x-flac",
)

TextMode = Literal["both", "punctuated", "raw"]


class RecognizeQuery(RequestModel):
    """The query of ``POST /v1/recognize``; unknown parameters are refused."""

    model: Annotated[str, StringConstraints(pattern=ID_PATTERN)] | None = Field(
        default=None,
        description="A model this worker pins. A model allowed on this path that it does not pin: 409 "
        "`model_not_loaded` (`details.pinned` lists the pinned ones); an unknown one, or one not allowed on "
        "this path: 422 `model_unavailable`. Without it the pinned model that covers `language` serves the "
        "request; with `language=auto` the first pinned model that detects the language; without a "
        "`language` the first pinned model.",
    )
    language: Annotated[str, StringConstraints(pattern=f"(^auto$)|({LANGUAGE_PATTERN})")] | None = Field(
        default=None,
        description="A language code, or `auto`. Without it (or with `auto`) a model that detects the "
        "language detects it, a model of one language uses that one, and any other model refuses with 422 "
        "`invalid_params`. A language no pinned model covers (or the given `model` does not cover): 422 "
        "`unsupported_language` with `details.supported`.",
        examples=["th", "en"],
    )
    words: bool = Field(default=False, description="Add word times (`words`), where the model gives them.")
    text: TextMode = Field(
        default="both",
        description="Which text to return: `punctuated` (`text`), `raw` (`text_raw`) or `both`; the other is null.",
    )


class RecognizedAudio(ResponseModel):
    duration_ms: int = Field(description="Length of the audio as decoded.")
    sample_rate: int = Field(description="Sample rate of the audio as sent.")
    channels: int = Field(description="Channels of the audio as sent (mixed down to one).")
    resampled: bool = Field(description="True when the audio was converted to 16 kHz mono for the model.")


class RecognizedWord(ResponseModel):
    w: str = Field(description="The word.")
    start_ms: int
    end_ms: int
    conf: float | None = Field(default=None, description="Confidence, when the model gives one (none does yet).")


class RecognizeTimings(ResponseModel):
    decode: int = Field(description="Decoding the audio (ffmpeg), in milliseconds.")
    wait: int = Field(description="Waiting for the model (another request held it).")
    inference: int = Field(description="The model's recognition.")
    total: int = Field(description="From the request's start to the answer.")


class RecognizeResult(ResponseModel):
    """What ``POST /v1/recognize`` answers. A later streaming mode sends the same object."""

    request_id: str = Field(description="The same value as the `X-Request-Id` response header.")
    model: str = Field(description="The pinned model that recognised the audio.")
    language: str = Field(
        description="The language recognised: as requested, the model's one, or detected; `und` when a "
        "model that detects the language got audio below the silence threshold (nothing to detect)."
    )
    audio: RecognizedAudio
    no_speech: bool = Field(description="True when nothing was recognised (or the audio was below the silence level).")
    text: str | None = Field(description="Punctuated text; null with `text=raw`.")
    text_raw: str | None = Field(
        description="Plain lower-case text without punctuation; null with `text=punctuated`, and when the model "
        "gives no plain form (Whisper)."
    )
    words: list[RecognizedWord] | None = Field(
        default=None,
        description="With `words=true`: each word with its times (from the head `text` asks for); null without "
        "`words=true`, or when the model gives no word times (Whisper).",
    )
    timings_ms: RecognizeTimings


def request_body() -> dict[str, Any]:
    """The body of ``POST /v1/recognize`` for the document: raw audio, or multipart with ``file``."""
    binary = {"schema": {"type": "string", "format": "binary"}}
    content: dict[str, Any] = {media: binary for media in AUDIO_TYPES}
    content["multipart/form-data"] = {
        "schema": {
            "type": "object",
            "required": ["file"],
            "properties": {"file": {"type": "string", "format": "binary", "description": "The audio."}},
        }
    }
    return {
        "required": True,
        "description": "The audio itself with its content type, or multipart with the audio as the `file` part. "
        "At most `RECOGNIZE_MAX_BYTES` (2 MB by default) and `RECOGNIZE_MAX_SECONDS` (45 s by default): 413 "
        "`too_large` above them. Another content type: 415 `unsupported_media_type`.",
        "content": content,
    }


# -- GET /v1/recognize/status (added in 0.3.0) ---------------------------------------


class PinnedModelStatus(ResponseModel):
    """One model the answering realtime worker pins."""

    id: str = Field(description="The model's catalogue id (`GET /v1/models`).")
    ready: bool = Field(description="Loaded and warmed up.")
    waiting: int = Field(description="Requests for this model waiting for its gate now.")
    busy: bool = Field(description="This model is recognising now (a request or a keep-warm round).")
    idle_secs: float = Field(
        description="Seconds since this model last finished a recognition (a request or a keep-warm round)."
    )
    load_error: str | None = Field(
        description="Why loading or warming up failed (the exception's type and message); null when it did not."
    )


class SlotUsage(ResponseModel):
    """A fixed number of slots of the answering worker, and how many are taken now."""

    in_use: int = Field(description="Slots taken now.")
    limit: int = Field(description="Slots there are; one more request than that answers 503 `busy`.")


class RecognizeStatus(ResponseModel):
    """The answering realtime worker: its pinned models, gates and slots. Added in 0.3.0."""

    ready: bool = Field(description="Every pinned model is loaded and warm (the model half of `GET /readyz`).")
    shared_gate: bool = Field(
        description="`REALTIME_SHARED_GATE`: one gate for every pinned model, so one recognition runs at a time "
        "on the worker and `max_waiting` is one waiting room for all of them. False: a gate and a waiting room "
        "per model."
    )
    max_waiting: int = Field(description="`RECOGNIZE_MAX_WAITING`: the size of each waiting room.")
    models: list[PinnedModelStatus] = Field(description="The pinned models in `REALTIME_MODELS` order.")
    decode_slots: SlotUsage = Field(description="Audio decodes running now (ffmpeg, before the gate).")
    body_slots: SlotUsage = Field(description="Request bodies being read into memory now.")

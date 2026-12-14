"""``POST /v1/transcriptions``: the request.

Only options the service can honour are accepted; unknown fields are refused with
``422 invalid_params``, so a client never believes an option took effect when it did
not. ``language_candidates``, ``code_switching`` and ``retention.transcript_days`` were
added in 0.2.0, ``processing`` in 0.4.0. Later releases add fields (``hints``, ``fallback``,
``audio``, ``webhook``, ``url``, speaker bounds, per-language model pins) without changing
these; until then each of them is refused like any unknown field.
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints

from specivo_speech.api.v1.schemas.common import (
    LANGUAGE_PATTERN,
    ClientRef,
    LanguageCode,
    Metadata,
    RequestModel,
    WebhookEndpointId,
)
from specivo_speech.api.v1.schemas.files import FileName


class WordTimings(StrEnum):
    REQUIRED = "required"  # refuse (422 alignment_unavailable) when the model cannot give them
    PREFERRED = "preferred"  # when the model can; a warning when it cannot
    OFF = "off"  # no word lists in the transcript


class DiarizationMode(StrEnum):
    REQUIRED = "required"  # refuse (422 diarization_unavailable) when no diarizer can run
    PREFERRED = "preferred"  # when possible; a warning when it was skipped
    OFF = "off"


class Diarization(RequestModel):
    """The object form of `diarization`; speaker bounds and `channels` mode come later."""

    mode: DiarizationMode


class SourceRetention(StrEnum):
    KEEP = "keep"
    DELETE_ON_SUCCESS = "delete_on_success"


RETENTION_SOURCE_TEXT = (
    "`keep` (default): this job does not delete the file; the file's own expiry applies. "
    "`delete_on_success`: delete the input file's content as soon as this job succeeded "
    "(its row stays as `deleted`)."
)


class SourceOnlyRetention(RequestModel):
    """The `retention` of a request that makes files (conversions): the source only."""

    source: SourceRetention = Field(default=SourceRetention.KEEP, description=RETENTION_SOURCE_TEXT)


TRANSCRIPT_DAYS_TEXT = (
    "Days the transcript is kept after it is stored; then it is deleted (410 `transcript_expired`). "
    "Default: the tenant's period (the deployment's `RETENTION_TRANSCRIPT_DAYS` unless the tenant has its own). "
    "At most the deployment's cap (`RETENTION_TRANSCRIPT_MAX_DAYS`; above it: 422 `invalid_params`, "
    "`out_of_range`). Added in 0.2.0."
)


# The transcription request's `retention` keeps the component name `Retention` it had in
# 0.1.0: inside /v1 a request property's schema may gain fields, never change its name.
class Retention(SourceOnlyRetention):
    transcript_days: int | None = Field(default=None, ge=1, le=36500, description=TRANSCRIPT_DAYS_TEXT)


ModelId = Annotated[str, StringConstraints(min_length=1, max_length=100)]


_PIN = (
    "A model id from `GET /v1/capabilities` (`models`). A pinned model that is unknown or not installed on a "
    "running worker gives 422 `model_unavailable`; one that does not cover the language, 422 "
    "`unsupported_language`. Never a substitute."
)


class ModelPins(RequestModel):
    recognition: ModelId | None = Field(default=None, description=f"The recogniser. {_PIN}")
    alignment: ModelId | None = Field(
        default=None, description=f"The aligner (used only when the recogniser gives no word timings). {_PIN}"
    )
    diarization: ModelId | None = Field(default=None, description=f"The speaker separation model. {_PIN}")


class CodeSwitching(StrEnum):
    OFF = "off"  # one language for the whole file (given or detected)
    SEGMENTS = "segments"  # detect each chunk and route it to its language's recogniser


# The most candidate languages a request may name.
MAX_CANDIDATES = 5

CODE_SWITCHING_TEXT = (
    "`off` (default): one language for the whole file, given or detected from three samples of its "
    "speech. `segments`: the language of every chunk (cut at pauses) is detected and each chunk is "
    "recognised by the recogniser of its language; every segment carries its language. Switching inside "
    "a sentence is not split. Needs detection: refused (422 `invalid_params`) with a `language` other "
    "than `auto`. Added in 0.2.0."
)
LANGUAGE_CANDIDATES_TEXT = (
    "Candidate languages (1 to 5, compared by their primary subtag): detection may only answer with one "
    "of them. Implies detection: refused (422 `invalid_params`) with a `language` other than `auto`. "
    "One candidate runs that language without detection. A candidate no installed recogniser covers is "
    "422 `unsupported_language`; no installed recogniser that detects among them, 422 "
    "`language_detection_unavailable`. Added in 0.2.0."
)


class Processing(StrEnum):
    ANY = "any"  # whatever the deployment, tenant and key allow (local only unless all three allow a vendor)
    LOCAL = "local"  # never send audio out of the deployment


PROCESSING_TEXT = (
    "`any` (default): the planner may choose a remote engine when the deployment, the tenant's vendor "
    "allow-list and this key all allow its vendor and a credential exists (local only otherwise, the "
    "default of every level). `local`: no audio leaves the deployment; a remote model pinned with it is "
    "422 `policy_forbids_remote`. A request can only narrow what the levels above allow. Added in 0.4.0."
)


class Tier(StrEnum):
    FAST = "fast"
    BALANCED = "balanced"
    ACCURATE = "accurate"


Language = Annotated[
    str,
    StringConstraints(pattern=f"(^auto$)|({LANGUAGE_PATTERN})"),
    Field(
        description="`auto` (detect) or a language code. Without it the tenant's default language "
        "applies, else `auto`; with `language_candidates` or `code_switching: segments`, `auto`. On a deployment "
        "where no installed recogniser detects the language, `auto` runs the one language installed, "
        "or is refused with 422 `unsupported_language` (`details.reason`: `detection_unavailable`; "
        "`language_detection_unavailable` with `language_candidates` or `code_switching: segments`).",
        examples=["auto", "th"],
    ),
]


class TranscriptionOptions(RequestModel):
    """Options shared by the JSON and the multipart form of the request."""

    language: Language | None = None
    language_candidates: list[LanguageCode] | None = Field(
        default=None, min_length=1, max_length=MAX_CANDIDATES, description=LANGUAGE_CANDIDATES_TEXT
    )
    code_switching: CodeSwitching = Field(default=CodeSwitching.OFF, description=CODE_SWITCHING_TEXT)
    tier: Tier = Field(
        default=Tier.BALANCED,
        description="The quality tier the recogniser is chosen by (the deployment's routing rules first, then the "
        "installed models of this tier, else of the nearest one).",
    )
    models: ModelPins | None = Field(
        default=None, description="Pins per stage; without them the planner chooses (see `GET /v1/capabilities`)."
    )
    word_timings: WordTimings = WordTimings.PREFERRED
    processing: Processing = Field(default=Processing.ANY, description=PROCESSING_TEXT)
    diarization: DiarizationMode | Diarization = Field(
        default=DiarizationMode.PREFERRED,
        description="A mode (`required`, `preferred`, `off`) or an object with `mode`.",
    )
    priority: int = Field(
        default=5,
        ge=0,
        le=9,
        description="0 to 9; higher runs first. Above the tenant's `max_priority` (5 unless the operator "
        "set another): 422 `priority_not_allowed` with `details.max_priority`.",
    )
    retention: Retention | None = None
    client_ref: ClientRef | None = None
    metadata: Metadata | None = None
    webhook_endpoint_id: WebhookEndpointId | None = None


class TranscriptionRequest(TranscriptionOptions):
    """`application/json` body: the media is a file uploaded before (`POST /v1/files`)."""

    file_id: uuid.UUID = Field(description="A `ready` file of the caller's tenant (else 404, or 409 `file_not_ready`).")


class TranscriptionForm(RequestModel):
    """`multipart/form-data` body: upload and transcribe in one call.

    The upload becomes a file resource (`input_file_id` on the job) exactly as with
    `POST /v1/files`. Options travel as one JSON text part, `options`, with the fields
    of the JSON form except `file_id`. An error inside it names the field as
    `location: form`, `field: options.<path>`.
    """

    file: bytes = Field(json_schema_extra={"format": "binary"}, description="The media.")
    filename: FileName | None = Field(
        default=None, description="Stored with the file only when sent; see `POST /v1/files`."
    )
    options: str | None = Field(
        default=None,
        description='`TranscriptionOptions` as JSON text, e.g. `{"language": "th", "diarization": "off"}`.',
        json_schema_extra={"contentMediaType": "application/json"},
    )

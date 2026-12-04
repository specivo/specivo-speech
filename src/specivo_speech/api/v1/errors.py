"""The one error body of ``/v1``, for every status.

```json
{"error": {"code": "invalid_params", "message": "The request has invalid fields.",
           "retryable": false, "details": null,
           "fields": [{"location": "body", "field": "diarization.mode",
                       "code": "literal_error", "message": "Input should be ..."}]},
 "request_id": "0193b2f1-02aa-7e0f-b1c4-77d2a9f0c3e8"}
```

``code`` is stable and clients switch on it; ``message`` is for people and may change.
Codes are only added inside ``/v1``, so a client treats an unknown code by its status.
No message, detail or field error ever repeats a submitted value: request bodies may
hold hints, metadata or file names, which never appear in errors or logs.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ErrorCode(StrEnum):
    """Every code ``/v1`` answers with, by status (codes of later releases are added)."""

    # 400
    BAD_REQUEST = "bad_request"
    # 401
    UNAUTHORIZED = "unauthorized"
    # 403
    FORBIDDEN = "forbidden"
    # 404
    NOT_FOUND = "not_found"
    # 405
    METHOD_NOT_ALLOWED = "method_not_allowed"
    # 409
    IDEMPOTENCY_KEY_REUSED = "idempotency_key_reused"
    IDEMPOTENCY_KEY_IN_PROGRESS = "idempotency_key_in_progress"
    JOB_NOT_CANCELLABLE = "job_not_cancellable"
    JOB_NOT_RETRYABLE = "job_not_retryable"
    JOB_ACTIVE = "job_active"
    FILE_IN_USE = "file_in_use"
    FILE_NOT_READY = "file_not_ready"
    TRANSCRIPT_NOT_READY = "transcript_not_ready"
    # 413
    TOO_LARGE = "too_large"
    # 415
    UNSUPPORTED_MEDIA_TYPE = "unsupported_media_type"
    # 422
    INVALID_PARAMS = "invalid_params"
    INVALID_LANGUAGE = "invalid_language"
    UNSUPPORTED_LANGUAGE = "unsupported_language"
    MODEL_UNAVAILABLE = "model_unavailable"
    ALIGNMENT_UNAVAILABLE = "alignment_unavailable"
    DIARIZATION_UNAVAILABLE = "diarization_unavailable"
    FORMAT_UNAVAILABLE = "format_unavailable"
    # 429 (quotas and rate limits come later; the codes are reserved now)
    RATE_LIMITED = "rate_limited"
    QUOTA_EXCEEDED = "quota_exceeded"
    QUEUE_FULL = "queue_full"
    # 500
    INTERNAL_ERROR = "internal_error"
    # 503
    NOT_READY = "not_ready"
    BUSY = "busy"


class FieldError(BaseModel):
    """One invalid input field. Never carries the submitted value."""

    model_config = ConfigDict(extra="forbid")

    location: str = Field(description="Where the field is: `body`, `form`, `query`, `path` or `header`.")
    field: str = Field(
        description="Dotted path inside the location, e.g. `diarization.mode` or `Idempotency-Key`; "
        "list positions are numbers (`languages.1`)."
    )
    code: str = Field(description="Why it is invalid, e.g. `missing`, `extra_forbidden`, `string_too_long`.")
    message: str = Field(description="For people; may change.")


class ErrorDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(
        description="Stable error code; clients switch on it. Treat an unknown code by its HTTP status.",
        examples=["invalid_params"],
    )
    message: str = Field(description="For people; may change. Never contains audio, transcript text or request values.")
    retryable: bool = Field(
        description="True when the same request may succeed later without a change "
        "(429, 503, some 409s, 500). Honour `Retry-After` when it is set."
    )
    details: dict[str, Any] | None = Field(
        default=None,
        description='Code-specific facts, e.g. `{"supported": ["en", "th"]}` for `unsupported_language`.',
    )
    fields: list[FieldError] | None = Field(
        default=None, description="Invalid fields, for `invalid_params` and other 422 codes."
    )


class ErrorBody(BaseModel):
    """The body of every error response."""

    model_config = ConfigDict(extra="forbid")

    error: ErrorDetail
    request_id: str = Field(description="The same value as the `X-Request-Id` response header.")


# What each status means, for the OpenAPI responses of every route.
STATUS_DESCRIPTIONS: dict[int, str] = {
    400: "Malformed request (`bad_request`): unparsable JSON or multipart, a bad cursor.",
    401: "No key, or a key that is unknown, revoked, expired or of a suspended tenant (`unauthorized`).",
    403: "The key lacks the route's scope, or the client address is outside the key's networks (`forbidden`).",
    404: "Unknown id, or one of another tenant (`not_found`): the two are indistinguishable.",
    409: "A conflict with the state of a resource or of an idempotency key.",
    413: "Body or file above the deployment's limit (`too_large`).",
    415: "Content type not accepted by this route (`unsupported_media_type`).",
    422: "Valid syntax, but the request cannot run (`invalid_params` with `fields`, or a specific code).",
    429: "Rate limit or quota (`rate_limited`, `quota_exceeded`, `queue_full`); always with `Retry-After`.",
    500: "Unexpected server error (`internal_error`); retryable.",
    503: "Not ready or too busy (`not_ready`, `busy`); always with `Retry-After`.",
}

# Statuses whose answers carry Retry-After.
RETRY_AFTER_STATUSES = frozenset({429, 503})

# Every authenticated route can answer these.
COMMON_STATUSES = (401, 403, 429, 500, 503)

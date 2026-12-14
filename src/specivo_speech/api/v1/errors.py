"""The one error body of ``/v1``, for every status.

```json
{"error": {"code": "invalid_params", "message": "The request has invalid fields.",
           "retryable": false, "details": null,
           "fields": [{"location": "body", "field": "diarization.mode",
                       "code": "invalid_value", "message": "Input should be 'required', 'preferred' or 'off'"}]},
 "request_id": "0193b2f1-02aa-7e0f-b1c4-77d2a9f0c3e8"}
```

``code`` is stable and clients switch on it; ``message`` is for people and may change.
Codes are only added inside ``/v1``, so a client treats an unknown code by its status.
No message, detail or field error ever repeats a submitted value: request bodies may
hold hints, metadata or file names, which never appear in errors or logs.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum
from typing import Any, TypedDict, Unpack

from pydantic import Field, field_validator

from specivo_speech.api.v1.schemas.common import NO_CONTROLS, ResponseModel, open_string


class ErrorCode(StrEnum):
    """Every code ``/v1`` answers with, by status (codes of later releases are added)."""

    # 400
    BAD_REQUEST = "bad_request"
    BAD_AUDIO = "bad_audio"  # recognize: the body is not decodable audio
    # 401
    UNAUTHORIZED = "unauthorized"
    # 403
    FORBIDDEN = "forbidden"
    INSUFFICIENT_SCOPE = "insufficient_scope"
    ADDRESS_NOT_ALLOWED = "address_not_allowed"
    # 404
    NOT_FOUND = "not_found"
    # 405
    METHOD_NOT_ALLOWED = "method_not_allowed"
    # 408
    REQUEST_TIMEOUT = "request_timeout"
    # 409
    IDEMPOTENCY_KEY_REUSED = "idempotency_key_reused"
    IDEMPOTENCY_KEY_IN_PROGRESS = "idempotency_key_in_progress"
    JOB_NOT_CANCELLABLE = "job_not_cancellable"
    JOB_NOT_RETRYABLE = "job_not_retryable"
    JOB_ACTIVE = "job_active"
    FILE_IN_USE = "file_in_use"
    FILE_NOT_READY = "file_not_ready"
    FILE_DELETED = "file_deleted"
    FILE_FAILED = "file_failed"
    TRANSCRIPT_NOT_READY = "transcript_not_ready"
    TRANSCRIPT_UNAVAILABLE = "transcript_unavailable"
    MODEL_NOT_LOADED = "model_not_loaded"  # recognize: a known model this worker does not pin
    WEBHOOK_ENDPOINT_LIMIT = "webhook_endpoint_limit"  # the tenant has the most endpoints allowed
    WEBHOOK_ENDPOINT_DISABLED = "webhook_endpoint_disabled"  # a ping or redelivery to an endpoint that is off
    WEBHOOK_DELIVERY_PENDING = "webhook_delivery_pending"  # redeliver while it is still being attempted
    # 410 (added in 0.2.0)
    TRANSCRIPT_EXPIRED = "transcript_expired"  # deleted by retention
    TRANSCRIPT_DELETED = "transcript_deleted"  # deleted by DELETE /v1/transcripts/{id}
    # 413
    TOO_LARGE = "too_large"
    # 415
    UNSUPPORTED_MEDIA_TYPE = "unsupported_media_type"
    # 422
    INVALID_PARAMS = "invalid_params"
    INVALID_LANGUAGE = "invalid_language"
    UNSUPPORTED_LANGUAGE = "unsupported_language"
    LANGUAGE_DETECTION_UNAVAILABLE = "language_detection_unavailable"
    MODEL_UNAVAILABLE = "model_unavailable"
    ALIGNMENT_UNAVAILABLE = "alignment_unavailable"
    DIARIZATION_UNAVAILABLE = "diarization_unavailable"
    FORMAT_UNAVAILABLE = "format_unavailable"
    PRIORITY_NOT_ALLOWED = "priority_not_allowed"
    INVALID_RANGES = "invalid_ranges"  # edits: ranges that conflict, or with the recording (added in 0.2.0)
    PRESET_UNAVAILABLE = "preset_unavailable"  # the media workers' ffmpeg lacks the encoder or muxer (added in 0.3.0)
    URL_NOT_ALLOWED = "url_not_allowed"  # fetch by URL: off, or the URL is not on the allow-list (added in 0.4.0)
    POLICY_FORBIDS_REMOTE = "policy_forbids_remote"  # a pinned remote model the policy does not allow (0.4.0)
    # 429 (added in 0.3.0: rate limits, quotas, admission control)
    RATE_LIMITED = "rate_limited"
    QUOTA_EXCEEDED = "quota_exceeded"
    QUEUE_FULL = "queue_full"
    # 500
    INTERNAL_ERROR = "internal_error"
    # 503
    NOT_READY = "not_ready"
    BUSY = "busy"
    WEBHOOKS_UNAVAILABLE = "webhooks_unavailable"  # no SPEECH_SECRET_KEY, or webhooks are turned off
    URL_FETCH_UNAVAILABLE = "url_fetch_unavailable"  # fetch by URL is on without SPEECH_SECRET_KEY (added in 0.4.0)
    REMOTE_ENGINES_UNAVAILABLE = "remote_engines_unavailable"  # vendor credentials without SPEECH_SECRET_KEY (0.4.0)
    # 504 (recognize)
    DEADLINE_EXCEEDED = "deadline_exceeded"


class FieldCode(StrEnum):
    """Why a field is invalid: a short fixed list (Pydantic's own types are mapped onto it)."""

    MISSING = "missing"
    UNKNOWN_FIELD = "unknown_field"
    INVALID_TYPE = "invalid_type"
    INVALID_VALUE = "invalid_value"
    TOO_SHORT = "too_short"
    TOO_LONG = "too_long"
    OUT_OF_RANGE = "out_of_range"
    INVALID_JSON = "invalid_json"


# The longest field name an error echoes (a client can send any parameter name).
FIELD_NAME_MAX = 200


class FieldError(ResponseModel):
    """One invalid input field. Never carries the submitted value."""

    location: str = Field(description="Where the field is: `body`, `form`, `query`, `path` or `header`.")
    field: str = Field(
        description="Dotted path inside the location, e.g. `diarization.mode`, `options.diarization.mode` "
        "(inside a multipart JSON part) or `Idempotency-Key`; list positions are numbers (`language_candidates.1`)."
    )
    code: str = open_string(FieldCode, "Why it is invalid.")
    message: str = Field(description="For people; may change.")

    @field_validator("field", mode="before")
    @classmethod
    def _short(cls, value: object) -> object:
        """A field name is echoed from the request: never more than ``FIELD_NAME_MAX`` characters."""
        return value[:FIELD_NAME_MAX] if isinstance(value, str) else value


class ErrorDetail(ResponseModel):
    code: str = open_string(ErrorCode, "Stable error code; clients switch on it, an unknown one by its HTTP status.")
    message: str = Field(description="For people; may change. Never contains audio, transcript text or request values.")
    retryable: bool = Field(
        description="True when the same request may succeed later without a change "
        "(429, 503, some 409s, 500). Honour `Retry-After` when it is set."
    )
    details: dict[str, Any] | None = Field(
        default=None,
        description='Code-specific facts, e.g. `{"required_scope": "batch"}` for `insufficient_scope`.',
    )
    fields: list[FieldError] | None = Field(
        default=None, description="Invalid fields, for `invalid_params` and other 422 codes."
    )


class ErrorBody(ResponseModel):
    """The body of every error response."""

    error: ErrorDetail
    request_id: str = Field(description="The same value as the `X-Request-Id` response header.")


# What each status means, for the OpenAPI responses of every route.
STATUS_DESCRIPTIONS: dict[int, str] = {
    400: "Malformed request (`bad_request`): unparsable JSON or multipart, a bad cursor.",
    401: "No key, or a key that is unknown, revoked, expired or of a suspended tenant (`unauthorized`).",
    403: "The key lacks the route's scope (`insufficient_scope`, `details.required_scope`), or the client "
    "address is outside the key's networks (`address_not_allowed`).",
    404: "Unknown id, or one of another tenant (`not_found`): the two are indistinguishable.",
    405: "The path exists, the method does not (`method_not_allowed`); `Allow` lists the methods.",
    408: "An upload arrived too slowly (`request_timeout`): below the deployment's minimum rate after a grace "
    "period. The connection is closed; retry, faster or from closer.",
    409: "A conflict with the state of a resource or of an idempotency key.",
    410: "Gone for good: a transcript deleted by retention (`transcript_expired`) or by "
    "`DELETE /v1/transcripts/{id}` (`transcript_deleted`).",
    413: "Body, file or transcript to render above the deployment's limit (`too_large`); with `details.quota` "
    "(added in 0.3.0): a quota of the tenant, e.g. `storage_gb`, or a job larger than an audio quota by itself.",
    415: "Content type not accepted by this route (`unsupported_media_type`).",
    422: "Valid syntax, but the request cannot run (`invalid_params` with `fields`, or a specific code).",
    429: "Rate limit or quota (`rate_limited`, `quota_exceeded`, `queue_full`); always with `Retry-After`. "
    "`rate_limited`: the key's or the tenant's requests per minute, or too many failed key lookups from "
    "this address. `queue_full` and `quota_exceeded` name the limit in `details` (`quota`, `limit`, `used`, "
    "`unit`).",
    500: "Unexpected server error (`internal_error`); retryable.",
    503: "Not ready or too busy (`not_ready`, `busy`), or a feature the deployment has not configured "
    "(`webhooks_unavailable`); always with `Retry-After`.",
    504: "No result within the deadline (`deadline_exceeded`); the same request may succeed later.",
}

# Statuses whose answers always carry Retry-After.
RETRY_AFTER_STATUSES = frozenset({429, 503})

# Every authenticated route can answer these.
COMMON_STATUSES = (401, 403, 429, 500, 503)

# Seconds a client waits before trying again, where the server cannot know better.
RETRY_AFTER_SECS = 5


class ErrorExtras(TypedDict, total=False):
    details: Mapping[str, Any]
    fields: Iterable[FieldError]
    headers: Mapping[str, str]


class ApiError(Exception):
    """An error answer of ``/v1``; the exception handler renders it as ``ErrorBody``."""

    def __init__(
        self, status: int, code: ErrorCode, message: str, *, retryable: bool = False, **extras: Unpack[ErrorExtras]
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = retryable
        details, fields = extras.get("details"), extras.get("fields")
        self.details = dict(details) if details is not None else None
        self.fields = list(fields) if fields is not None else None
        self.headers = dict(extras.get("headers") or {})

    def body(self, request_id: str) -> ErrorBody:
        return ErrorBody(
            error=ErrorDetail(
                code=self.code,
                message=self.message,
                retryable=self.retryable,
                details=self.details,
                fields=self.fields,
            ),
            request_id=request_id,
        )


def not_found(what: str = "resource") -> ApiError:
    return ApiError(404, ErrorCode.NOT_FOUND, f"No such {what}.")


def invalid_params(fields: Iterable[FieldError]) -> ApiError:
    return ApiError(422, ErrorCode.INVALID_PARAMS, "The request has invalid fields.", fields=fields)


def bad_request(message: str) -> ApiError:
    return ApiError(400, ErrorCode.BAD_REQUEST, message)


def rate_limited(retry_after: int, headers: dict[str, str] | None = None) -> ApiError:
    """429 ``rate_limited``; ``retry_after`` in seconds."""
    return ApiError(
        429,
        ErrorCode.RATE_LIMITED,
        "Too many requests; retry after the time in Retry-After.",
        retryable=True,
        headers={**(headers or {}), "Retry-After": str(retry_after)},
    )


def retry_later(status: int, code: ErrorCode, message: str, secs: int = RETRY_AFTER_SECS) -> ApiError:
    return ApiError(status, code, message, retryable=True, headers={"Retry-After": str(secs)})


# Pydantic's error types onto our field codes; anything not listed is `invalid_value`.
_PYDANTIC_CODES: dict[str, FieldCode] = {
    "missing": FieldCode.MISSING,
    "extra_forbidden": FieldCode.UNKNOWN_FIELD,
    "json_invalid": FieldCode.INVALID_JSON,
    "json_type": FieldCode.INVALID_JSON,
    "string_too_short": FieldCode.TOO_SHORT,
    "too_short": FieldCode.TOO_SHORT,
    "bytes_too_short": FieldCode.TOO_SHORT,
    "string_too_long": FieldCode.TOO_LONG,
    "too_long": FieldCode.TOO_LONG,
    "bytes_too_long": FieldCode.TOO_LONG,
    "greater_than": FieldCode.OUT_OF_RANGE,
    "greater_than_equal": FieldCode.OUT_OF_RANGE,
    "less_than": FieldCode.OUT_OF_RANGE,
    "less_than_equal": FieldCode.OUT_OF_RANGE,
    "multiple_of": FieldCode.OUT_OF_RANGE,
    "uuid_parsing": FieldCode.INVALID_VALUE,
}
_TYPE_ERRORS = (
    "_type",
    "_parsing",
    "model_attributes_type",
    "dict_type",
    "list_type",
    "is_instance_of",
)


def field_code(pydantic_type: str) -> FieldCode:
    if pydantic_type in _PYDANTIC_CODES:
        return _PYDANTIC_CODES[pydantic_type]
    if pydantic_type.endswith(_TYPE_ERRORS) and pydantic_type not in ("enum", "literal_error"):
        return FieldCode.INVALID_TYPE
    return FieldCode.INVALID_VALUE


def field_errors(
    errors: Iterable[Mapping[str, Any]], *, location: str | None = None, prefix: str | None = None
) -> list[FieldError]:
    """Pydantic's (or FastAPI's) errors as ``FieldError`` items, without the input values.

    ``loc`` starts with the location (``body``, ``query``, ``path``, ``header``) for
    FastAPI's errors; for a model validated by hand pass ``location`` (and ``prefix``,
    the form part the JSON came from).
    """
    found = []
    for error in errors:
        loc = [str(p) for p in error.get("loc", ()) if not _union_tag(p)]
        where = location
        if where is None:
            where, loc = (loc[0], loc[1:]) if loc else ("body", [])
        if prefix:
            loc = [prefix, *loc]
        found.append(
            FieldError(
                location=where,
                field=".".join(loc),
                code=field_code(str(error.get("type", ""))),
                message=_message(error),
            )
        )
    return _deepest(found)


def _union_tag(part: object) -> bool:
    """A union member's tag in a ``loc`` (``Diarization``, ``str-enum[DiarizationMode]``): our
    field names are snake_case, so a class name or a bracketed type is never a field."""
    if not isinstance(part, str):
        return False
    return "[" in part or "-" in part or (part[:1].isupper() and part.isidentifier())


def _deepest(found: list[FieldError]) -> list[FieldError]:
    """One error per field; a union that failed in every member reports the deepest path
    (``diarization.mode``, not ``diarization`` as well)."""
    out: list[FieldError] = []
    for item in found:
        if any(o.location == item.location and o.field == item.field and o.code == item.code for o in out):
            continue
        if any(o.location == item.location and o.field.startswith(item.field + ".") for o in found):
            continue
        out.append(item)
    return out


def _message(error: Mapping[str, Any]) -> str:
    """Pydantic's message, which names the constraint, never the input value."""
    if error.get("type") == "string_pattern_mismatch" and (error.get("ctx") or {}).get("pattern") == NO_CONTROLS:
        return "No control characters (U+0000 to U+001F, U+007F) allowed."
    message = str(error.get("msg", "Invalid value"))
    # A custom validator's ValueError is prefixed "Value error, ".
    return message.removeprefix("Value error, ")

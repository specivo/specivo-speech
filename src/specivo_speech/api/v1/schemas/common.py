"""Types shared by the ``/v1`` schemas: the two model bases, references, metadata, pages.

- **Requests** (``RequestModel``) refuse unknown fields: a client never believes an
  option took effect when this release does not know it.
- **Responses** (``ResponseModel``) are open: no ``additionalProperties: false``, so a
  client generated from this document keeps working when ``/v1`` adds a field.
- **Enumerations in responses** are closed only where a new value would change what a
  client must do (``JobStatus``, ``FileStatus``, ``word_timings``, a stage's ``status``,
  ``DiarizationMode``, ``SourceRetention``). Lists that grow (job types, file roles,
  error, warning and event codes, stage names, flags) are plain strings with their
  current values in ``x-known-values``; a client treats an unknown value as "unknown".
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable
from enum import StrEnum
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints


class RequestModel(BaseModel):
    """A request body or query: unknown fields are refused (422 ``invalid_params``)."""

    model_config = ConfigDict(extra="forbid")


class ResponseModel(BaseModel):
    """A response: open to fields added inside ``/v1``."""

    model_config = ConfigDict(extra="ignore")


def known_values(values: Iterable[str] | type[StrEnum]) -> dict[str, Any]:
    """``json_schema_extra`` of an open string: the values this release knows."""
    return {"x-known-values": [str(v) for v in values]}


def no_default(schema: dict[str, Any]) -> None:
    """``json_schema_extra`` of a request field that was required once: with ``SkipJsonSchema[None]``
    it is optional in the document and nothing else of it changed."""
    schema.pop("default", None)


def not_null(schema: dict[str, Any]) -> None:
    """``json_schema_extra`` of a ``X | None`` request field that was required once: the document
    shows it as before, only optional. (``SkipJsonSchema[None]`` would do, but an error of such a
    union names its members: ``preset.none``.)"""
    no_default(schema)
    schema.update(next(one for one in schema.pop("anyOf") if one.get("type") != "null"))


def open_string(values: Iterable[str] | type[StrEnum], description: str, **kwargs: Any) -> Any:
    """A response field that is a string from a list that grows."""
    return Field(
        description=description + " Values are added inside `/v1`; treat an unknown one as unknown.",
        json_schema_extra=known_values(values),
        **kwargs,
    )


# Limits of the opaque consumer fields. The service never reads them; they are
# returned exactly as submitted and never logged.
CLIENT_REF_MAX = 200
METADATA_MAX_KEYS = 50
METADATA_MAX_BYTES = 8192

# Text fields echoed back or used as filters hold no control characters (C0, DEL): a
# NUL cannot reach the database, a line break cannot forge a log line.
NO_CONTROLS = r"^[^\x00-\x1f\x7f]+$"

PAGE_LIMIT_DEFAULT = 50
PAGE_LIMIT_MAX = 200

ClientRef = Annotated[
    str,
    StringConstraints(min_length=1, max_length=CLIENT_REF_MAX, pattern=NO_CONTROLS),
    Field(
        description="An opaque reference of the client (at most 200 characters, no control characters), "
        "returned unchanged and usable as a list filter. Do not put anything here you would not store in "
        "another system."
    ),
]


def _has_nul(value: object) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_has_nul(k) or _has_nul(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_nul(v) for v in value)
    return False


def _check_metadata(value: dict[str, Any]) -> dict[str, Any]:
    if _has_nul(value):
        raise ValueError("no NUL characters (\\u0000) in keys or strings")
    if len(value) > METADATA_MAX_KEYS:
        raise ValueError(f"at most {METADATA_MAX_KEYS} keys")
    if len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()) > METADATA_MAX_BYTES:
        raise ValueError(f"at most {METADATA_MAX_BYTES} bytes as compact JSON")
    return value


Metadata = Annotated[
    dict[str, Any],
    AfterValidator(_check_metadata),
    Field(
        description="Opaque JSON object of the client (at most 50 keys, 8 KiB as compact JSON, no NUL "
        "characters), returned unchanged. Not searchable."
    ),
]

WebhookEndpointId = Annotated[
    uuid.UUID,
    Field(
        description="A webhook endpoint of the tenant (`POST /v1/webhook-endpoints`) that receives this job's "
        "events instead of the tenant's default endpoint (or, without a default, every endpoint). Its event "
        "list still applies; a deleted endpoint gets nothing. Unknown id: 422 `invalid_params`. Added in 0.3.0."
    ),
]

# A language code: ISO 639-1 or 639-3 (lower case), optionally with a region (`pt-BR`).
LANGUAGE_PATTERN = r"^[a-z]{2,3}(-[A-Z]{2})?$"
LanguageCode = Annotated[str, StringConstraints(pattern=LANGUAGE_PATTERN), Field(examples=["en", "th"])]


class Page[T](ResponseModel):
    """One page of a list, newest first unless the route says otherwise.

    A page may hold fewer than `limit` items, even none, while `next_cursor` is not null
    (a filtered list reads a bounded number of rows per page). Keep following
    `next_cursor` until it is null.
    """

    data: list[T]
    next_cursor: str | None = Field(
        description="Pass as `cursor` (with the same filters) for the next page; null only on the last page. "
        "A page may be short, even empty, while this is set."
    )


class ListQuery(RequestModel):
    """Paging of every list: `limit` and an opaque `cursor`. Unknown query parameters are refused."""

    limit: int = Field(default=PAGE_LIMIT_DEFAULT, ge=1, le=PAGE_LIMIT_MAX, description="Page size, at most 200.")
    cursor: str | None = Field(
        default=None,
        max_length=512,
        pattern=NO_CONTROLS,
        description="`next_cursor` of the previous page. Opaque; valid only with the same filters "
        "(else 400 `bad_request`).",
    )

"""Types shared by the ``/v1`` schemas: references, metadata, pages."""

from __future__ import annotations

import json
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

# Limits of the opaque consumer fields. The service never reads them; they are
# returned exactly as submitted and never logged.
CLIENT_REF_MAX = 200
METADATA_MAX_KEYS = 50
METADATA_MAX_BYTES = 8192

PAGE_LIMIT_DEFAULT = 50
PAGE_LIMIT_MAX = 200

ClientRef = Annotated[
    str,
    StringConstraints(min_length=1, max_length=CLIENT_REF_MAX),
    Field(
        description="An opaque reference of the client (at most 200 characters), returned unchanged "
        "and usable as a list filter. Do not put anything here you would not store in another system."
    ),
]


def _check_metadata(value: dict[str, Any]) -> dict[str, Any]:
    if len(value) > METADATA_MAX_KEYS:
        raise ValueError(f"at most {METADATA_MAX_KEYS} keys")
    if len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()) > METADATA_MAX_BYTES:
        raise ValueError(f"at most {METADATA_MAX_BYTES} bytes as compact JSON")
    return value


Metadata = Annotated[
    dict[str, Any],
    AfterValidator(_check_metadata),
    Field(
        description="Opaque JSON object of the client (at most 50 keys, 8 KiB as compact JSON), "
        "returned unchanged. Not searchable."
    ),
]

# A language code: ISO 639-1 or 639-3 (lower case), optionally with a region (`pt-BR`).
LANGUAGE_PATTERN = r"^[a-z]{2,3}(-[A-Z]{2})?$"
LanguageCode = Annotated[str, StringConstraints(pattern=LANGUAGE_PATTERN), Field(examples=["en", "th"])]


class Page[T](BaseModel):
    """One page of a list, newest first unless the route says otherwise."""

    model_config = ConfigDict(extra="forbid")

    data: list[T]
    next_cursor: str | None = Field(
        description="Pass as `cursor` (with the same filters) for the next page; null on the last page."
    )


class ListQuery(BaseModel):
    """Paging of every list: `limit` and an opaque `cursor`."""

    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=PAGE_LIMIT_DEFAULT, ge=1, le=PAGE_LIMIT_MAX, description="Page size, at most 200.")
    cursor: str | None = Field(
        default=None,
        max_length=512,
        description="`next_cursor` of the previous page. Opaque; valid only with the same filters "
        "(else 400 `bad_request`).",
    )

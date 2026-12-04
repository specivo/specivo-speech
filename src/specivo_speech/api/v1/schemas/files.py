"""Files: media the service holds (an upload, later also fetched URLs and job outputs)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from specivo_speech.api.v1.schemas.common import ClientRef, ListQuery, Metadata, Page


class FileStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"
    DELETED = "deleted"


class FileRole(StrEnum):
    SOURCE = "source"
    CONVERTED = "converted"
    EDITED = "edited"


FileName = Annotated[
    str,
    StringConstraints(min_length=1, max_length=255),
    Field(
        description="The original file name, stored only when sent as this field (the multipart part's own "
        "file name is ignored). Shown back to the client; never used in a path or a download name."
    ),
]


class FileUploadForm(BaseModel):
    """The `multipart/form-data` body of `POST /v1/files`."""

    model_config = ConfigDict(extra="forbid")

    file: bytes = Field(
        json_schema_extra={"format": "binary"},
        description="The media. Streamed to storage; the size limit applies while it streams.",
    )
    filename: FileName | None = None
    client_ref: ClientRef | None = None
    metadata: str | None = Field(
        default=None,
        description="A JSON object as text (multipart has no JSON parts); the same limits as `metadata` on "
        "the file resource.",
    )


class FileResource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    status: FileStatus = Field(
        description="`ready` after an upload. `deleted`: the content is gone (deleted by the client, by "
        "`retention.source = delete_on_success` of a job, or by expiry); the row stays while jobs refer to it."
    )
    role: FileRole
    bytes: int | None = Field(description="Size of the content; null while `pending`.")
    sha256: str | None = Field(description="Hex SHA-256 of the content; null while `pending`.")
    filename: FileName | None
    client_ref: ClientRef | None
    metadata: Metadata | None
    created_at: datetime
    deleted_at: datetime | None


class FileList(Page[FileResource]):
    """A page of files."""


class FileListQuery(ListQuery):
    """Filters of `GET /v1/files`; all optional, combined with AND."""

    role: FileRole | None = None
    status: FileStatus | None = Field(default=None, description="Without it, every status except `deleted`.")
    client_ref: ClientRef | None = None

"""Files: media the service holds (uploads, fetched URLs and job outputs)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints

from specivo_speech.api.v1.schemas.common import (
    NO_CONTROLS,
    ClientRef,
    ListQuery,
    Metadata,
    Page,
    RequestModel,
    ResponseModel,
    open_string,
)


class FileStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    FAILED = "failed"
    DELETED = "deleted"


class FileRole(StrEnum):
    SOURCE = "source"
    RECOGNITION = "recognition"
    CONVERTED = "converted"
    EDITED = "edited"


FileName = Annotated[
    str,
    StringConstraints(min_length=1, max_length=255, pattern=NO_CONTROLS),
    Field(
        description="The original file name (no control characters), stored only when sent as this field "
        "(the multipart part's own file name is ignored). Shown back to the client; never used in a path or a "
        "download name."
    ),
]


NOTIFY_TEXT = (
    "`false`: no `file.expiring` webhook about this file. The other file events are not affected. Added in 0.4.0."
)


class FileUploadForm(RequestModel):
    """The `multipart/form-data` body of `POST /v1/files`."""

    file: bytes = Field(
        json_schema_extra={"format": "binary"},
        description="The media. The size limit applies while it is received (413 `too_large`).",
    )
    filename: FileName | None = None
    client_ref: ClientRef | None = None
    metadata: str | None = Field(
        default=None,
        description="A JSON object as text (multipart has no JSON parts); the same limits as `metadata` on "
        "the file resource. Errors name the field inside it: `location: form`, `field: metadata.<key>`.",
        json_schema_extra={"contentMediaType": "application/json"},
    )
    ttl_seconds: int | None = Field(
        default=None,
        ge=60,
        description="Delete the file this many seconds after the upload, whether jobs used it or not (a file a "
        "queued or running job reads waits for it). Without it, the file is kept the tenant's source period "
        "(`RETENTION_SOURCE_HOURS` by default) after its last job ended. At most the deployment's cap "
        "(`RETENTION_SOURCE_MAX_HOURS`; above it: 422 `invalid_params`, `out_of_range`). Added in 0.2.0.",
    )
    notify_before_expiry: bool = Field(default=True, description=NOTIFY_TEXT)


class FileFetchRequest(RequestModel):
    """The JSON body of `POST /v1/files`: a file fetched from a URL (added in 0.4.0)."""

    url: str = Field(
        min_length=1,
        max_length=2048,
        description="An `https` URL that answers a plain `GET` with the media bytes (a presigned object-storage "
        "URL, for example). It must start with one of the deployment's prefixes (`URL_FETCH_PREFIXES`) and one "
        "of the tenant's; off unless the deployment sets `URL_FETCH_ENABLED` (422 `url_not_allowed`). Never "
        "returned, logged or kept after the fetch: it is stored encrypted until then.",
    )
    filename: FileName | None = None
    client_ref: ClientRef | None = None
    metadata: Metadata | None = None
    ttl_seconds: int | None = Field(
        default=None, ge=60, description="As for an upload: counted from the create, not from the fetch."
    )
    notify_before_expiry: bool = Field(default=True, description=NOTIFY_TEXT)


class FetchStatus(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class FetchErrorCode(StrEnum):
    URL_NOT_ALLOWED = "url_not_allowed"
    ADDRESS_NOT_ALLOWED = "address_not_allowed"
    UNRESOLVABLE = "unresolvable"
    TOO_MANY_REDIRECTS = "too_many_redirects"
    HTTP_STATUS = "http_status"
    BAD_RESPONSE = "bad_response"
    TOO_LARGE = "too_large"
    QUOTA_EXCEEDED = "quota_exceeded"
    TIMEOUT = "timeout"
    CONNECTION_FAILED = "connection_failed"
    TLS_FAILED = "tls_failed"
    INVALID_URL = "invalid_url"
    SCHEME_NOT_ALLOWED = "scheme_not_allowed"
    SECRET_UNAVAILABLE = "secret_unavailable"
    FILE_GONE = "file_gone"
    EXPIRED = "expired"
    INTERRUPTED = "interrupted"
    INTERNAL_ERROR = "internal_error"


class FetchError(ResponseModel):
    code: str = open_string(FetchErrorCode, "Why the last attempt failed.")
    message: str = Field(description="For people; may change. Never contains the URL.")
    http_status: int | None = Field(default=None, description="The server's status, for `http_status`.")


class FileFetch(ResponseModel):
    """How the content of a file created from a URL is being fetched (added in 0.4.0)."""

    status: FetchStatus = Field(
        description="`pending` while the housekeeper fetches it (also between attempts); `succeeded`: the file is "
        "`ready`; `failed`: the file is `failed`."
    )
    host: str = Field(description="The URL's host (the rest of the URL is never shown).")
    attempts: int = Field(description="Attempts started so far, one that is running or was cut off included.")
    error: FetchError | None = Field(
        default=None, description="The last attempt's failure; while `pending` it is being tried again."
    )


class AudioStreamInfo(ResponseModel):
    index: int = Field(description="Position among the file's audio streams, from 0.")
    codec: str | None
    sample_rate: int | None
    channels: int | None
    duration_ms: int | None


class MediaInfo(ResponseModel):
    """What the media worker's probe found in the content."""

    container: str = Field(description="The container as ffprobe names it, e.g. `wav`, `mov,mp4,m4a,3gp,3g2,mj2`.")
    duration_ms: int | None
    stream_count: int = Field(description="Streams of every kind (audio, video, subtitles, data).")
    has_video: bool
    audio_streams: list[AudioStreamInfo]


class FileResource(ResponseModel):
    id: uuid.UUID
    status: FileStatus = Field(
        description="`ready` after an upload. `pending` while a file created from a URL is fetched, then `ready` "
        "or `failed` (see `fetch`). `deleted`: the content is gone (deleted by the client, with a "
        "file it was made from, by `retention.source = delete_on_success` of a job, by an edit's `delete_source`, "
        "or by expiry); the row stays while jobs refer to it, without `filename`, `client_ref`, `metadata` and "
        "`sha256` (cleared in 0.2.0)."
    )
    role: str = open_string(
        FileRole,
        "`source` (an upload); `recognition`: the audio the recognisers get, made from a source by the media "
        "worker (FLAC, 16 kHz, mono; deleted with its source); `converted`: an output of a conversion job "
        "(added in 0.2.0; deleted with its job, and with its source since it holds the same audio); `edited`: the "
        "output of an edit job (added in 0.2.0; deleted with its job, never with its source).",
    )
    derived_from: uuid.UUID | None = Field(default=None, description="The file this one was made from.")
    media: MediaInfo | None = Field(
        default=None, description="The probe of the content; null until a media job has read the file."
    )
    bytes: int | None = Field(description="Size of the content; null while `pending`.")
    sha256: str | None = Field(description="Hex SHA-256 of the content; null while `pending`.")
    filename: FileName | None
    client_ref: ClientRef | None
    metadata: Metadata | None
    created_at: datetime = Field(
        description="The time inside the file's id (UUID v7, whole milliseconds): when the upload, or the "
        "conversion that made the file, began."
    )
    expires_at: datetime | None = Field(
        description="When the content is deleted by retention (the housekeeper deletes it within its sweep "
        "interval after this). An upload's expiry moves on while jobs use it: it is kept the tenant's "
        "`source_hours` after its last job ended, unless the upload gave `ttl_seconds` (then fixed). A "
        "conversion's or an edit's output: `request.expiry.output_days` of its job. Recognition audio has "
        "none: it goes with the file it was made from. Null: kept until deleted. Set since 0.2.0."
    )
    deleted_at: datetime | None
    notify_before_expiry: bool = Field(
        default=True,
        description="Whether a `file.expiring` webhook is sent before it expires: as the upload or fetch asked, "
        "`true` for job outputs. Added in 0.4.0.",
    )
    fetch: FileFetch | None = Field(
        default=None, description="Set for a file created from a URL (added in 0.4.0); null for uploads and outputs."
    )


class FileList(Page[FileResource]):
    """A page of files."""


class FileListQuery(ListQuery):
    """Filters of `GET /v1/files`; all optional, combined with AND."""

    role: FileRole | None = None
    status: FileStatus | None = Field(default=None, description="Without it, every status except `deleted`.")
    client_ref: ClientRef | None = None


class ContentQuery(RequestModel):
    """`GET /v1/files/{id}/content`."""

    redirect: bool = Field(
        default=False, description="On an S3 store, answer 302 to a presigned URL instead of streaming."
    )

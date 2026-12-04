"""``/v1/files``: upload, read, list, download and delete media."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from fastapi.responses import Response

from specivo_speech.api.v1.routers._contract import (
    BATCH,
    READ,
    IdempotencyKey,
    not_built,
    route,
)
from specivo_speech.api.v1.schemas.files import FileList, FileListQuery, FileResource

router = APIRouter(prefix="/files", tags=["files"])

UPLOAD_BODY = {
    "required": True,
    "content": {
        "multipart/form-data": {
            "schema": {"$ref": "#/components/schemas/FileUploadForm"},
            "encoding": {"metadata": {"contentType": "application/json"}},
        }
    },
}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=FileResource,
    summary="Upload a file",
    **route(
        scope=BATCH,
        errors={400: (), 409: ("idempotency_key_reused", "idempotency_key_in_progress"), 413: (), 415: (), 422: ()},
        request_body=UPLOAD_BODY,
        idempotent_create=True,
    ),
)
async def create_file(idempotency_key: IdempotencyKey = None) -> FileResource:
    """Store media for later jobs. `multipart/form-data` with a `file` part; the body streams to
    storage and the size limit applies while it streams (413 `too_large`). Answers 201 with the file,
    `status: ready`. An idempotent replay compares the fields and the content's size and SHA-256."""
    raise not_built()


@router.get(
    "",
    response_model=FileList,
    summary="List files",
    **route(scope=READ, errors={400: (), 422: ()}),
)
async def list_files(query: Annotated[FileListQuery, Query()]) -> FileList:
    """The tenant's files, newest first."""
    raise not_built()


@router.get(
    "/{file_id}",
    response_model=FileResource,
    summary="Get a file",
    **route(scope=READ, errors={404: (), 422: ()}),
)
async def get_file(file_id: uuid.UUID) -> FileResource:
    raise not_built()


@router.get(
    "/{file_id}/content",
    response_class=Response,
    summary="Download a file's content",
    **route(
        scope=READ,
        errors={404: (), 409: ("file_not_ready",), 422: ()},
        extra_responses={
            200: {
                "description": "The bytes, `Content-Type: application/octet-stream` (the probed media type once "
                "files are probed), `Content-Disposition: attachment` with a generated name, `nosniff`.",
                "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            },
            302: {
                "description": "With `redirect=true` on an S3 store: `Location` is a presigned URL valid for "
                "at most 15 minutes.",
                "headers": {"Location": {"schema": {"type": "string", "format": "uri"}}},
            },
        },
    ),
)
async def get_file_content(
    file_id: uuid.UUID,
    redirect: Annotated[
        bool, Query(description="On an S3 store, answer 302 to a presigned URL instead of streaming.")
    ] = False,
) -> Response:
    """409 `file_not_ready` when the file is `pending`, `failed` or `deleted`."""
    raise not_built()


@router.delete(
    "/{file_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a file",
    **route(scope=BATCH, errors={404: (), 409: ("file_in_use",), 422: ()}),
)
async def delete_file(file_id: uuid.UUID) -> Response:
    """Delete the content now; the row stays as `deleted` while jobs refer to it. 409 `file_in_use`
    while a queued or running job reads it. Deleting a deleted file answers 204 again."""
    raise not_built()

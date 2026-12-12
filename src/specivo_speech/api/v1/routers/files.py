"""``/v1/files``: upload, read, list, download and delete media."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse

from specivo_speech.api.blobs import Blobs
from specivo_speech.api.v1.routers._contract import BATCH, READ, IdempotencyKey, route
from specivo_speech.api.v1.routers.deletion_receipts import RECEIPT_HEADER
from specivo_speech.api.v1.schemas.files import ContentQuery, FileList, FileListQuery, FileResource
from specivo_speech.api.v1.security import Reader, Writer
from specivo_speech.api.v1.services import files
from specivo_speech.api.v1.settings import ApiSettings

router = APIRouter(prefix="/files", tags=["files"])

UPLOAD_BODY = {
    "required": True,
    "content": {
        "application/json": {"schema": {"$ref": "#/components/schemas/FileFetchRequest"}},
        "multipart/form-data": {
            "schema": {"$ref": "#/components/schemas/FileUploadForm"},
            "encoding": {"metadata": {"contentType": "application/json"}},
        },
    },
}

LOCATION = {"Location": {"description": "The file: `/v1/files/{id}`.", "schema": {"type": "string"}}}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=FileResource,
    summary="Upload a file",
    **route(
        scope=BATCH,
        errors={
            400: (),
            408: (),
            409: ("idempotency_key_reused", "idempotency_key_in_progress"),
            413: ("too_large",),
            415: (),
            422: ("invalid_params", "url_not_allowed"),
            503: ("url_fetch_unavailable",),
        },
        create_body=UPLOAD_BODY,
        extra_responses={
            201: {
                "description": "The file: `status: ready` after an upload, `status: pending` with `fetch` for a URL.",
                "headers": LOCATION,
            }
        },
    ),
)
async def create_file(
    request: Request, principal: Writer, settings: ApiSettings, store: Blobs, idempotency_key: IdempotencyKey = None
) -> JSONResponse:
    """Store media for later jobs. `multipart/form-data` with a `file` part; the size limit applies
    while the body arrives (413 `too_large`). Answers 201 with the file, `status: ready`, and its
    `Location`. An idempotent replay compares the fields and the content's size and SHA-256.

    Or JSON with a `url` (added in 0.4.0, off unless the deployment turns it on): the URL must be
    `https` and on the allow-list of the deployment and of the tenant (422 `url_not_allowed` with
    `details.reason`: `disabled`, `invalid_url`, `scheme_not_allowed`, `not_on_allow_list`). Answers
    201 with the file `status: pending`; the service fetches it (redirects only within the
    allow-list, private and loopback addresses refused) and the file turns `ready` or `failed`, with
    the reason in `fetch.error`. Poll `GET /v1/files/{id}`."""
    answer = await files.create(request, principal.tenant, settings, store, idempotency_key)
    return answer.response()


@router.get(
    "", response_model=FileList, summary="List files", **route(scope=READ, errors={400: (), 422: ()}, query=True)
)
async def list_files(principal: Reader, settings: ApiSettings, query: Annotated[FileListQuery, Query()]) -> FileList:
    """The tenant's files, newest first. A page may be short, even empty, while `next_cursor` is set."""
    return await files.list_files(principal.tenant, query, settings)


@router.get(
    "/{file_id}", response_model=FileResource, summary="Get a file", **route(scope=READ, errors={404: (), 422: ()})
)
async def get_file(principal: Reader, file_id: uuid.UUID) -> FileResource:
    return await files.get(principal.tenant, file_id)


@router.get(
    "/{file_id}/content",
    response_class=Response,
    summary="Download a file's content",
    **route(
        scope=READ,
        errors={404: (), 409: ("file_not_ready", "file_failed", "file_deleted"), 422: ()},
        query=True,
        extra_responses={
            200: {
                "description": "The bytes, `Content-Type: application/octet-stream`, `Content-Disposition: "
                "attachment` with a generated name, `X-Content-Type-Options: nosniff`.",
                "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            },
            302: {
                "description": "With `redirect=true` on an S3 store: `Location` is a presigned URL valid for "
                "at most 15 minutes; it downloads as an attachment typed `application/octet-stream`.",
                "headers": {"Location": {"schema": {"type": "string", "format": "uri"}}},
            },
        },
    ),
)
async def get_file_content(
    principal: Reader, store: Blobs, file_id: uuid.UUID, query: Annotated[ContentQuery, Query()]
) -> Response:
    """409 `file_not_ready` while the file is `pending` (retryable); `file_failed` and `file_deleted`
    are final. Without an S3 store, `redirect=true` streams like `false`."""
    content = await files.content(principal.tenant, file_id, store, query.redirect)
    if content.redirect_to is not None:
        return RedirectResponse(content.redirect_to, status_code=status.HTTP_302_FOUND)
    assert content.chunks is not None
    headers = {
        "Content-Disposition": f'attachment; filename="{content.file.id}"',
        "X-Content-Type-Options": "nosniff",
    }
    if content.file.bytes is not None:
        headers["Content-Length"] = str(content.file.bytes)
    return StreamingResponse(content.chunks, media_type="application/octet-stream", headers=headers)


@router.delete(
    "/{file_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a file",
    **route(
        scope=BATCH,
        errors={404: (), 409: ("file_in_use",), 422: ()},
        extra_responses={204: {"description": "Deleted.", "headers": RECEIPT_HEADER}},
    ),
)
async def delete_file(principal: Writer, store: Blobs, file_id: uuid.UUID) -> Response:
    """Delete the content now, with every file that holds the same audio: its recognition audio and its
    conversions (`role: converted`), and theirs (added in 0.2.0). An edit's output holds other audio and
    stays. The rows stay as `deleted` tombstones without `filename`, `client_ref`, `metadata` and `sha256`.
    409 `file_in_use` while a queued or running job reads any of them. The answer comes after the
    content is removed; `Deletion-Receipt` names the receipt (added in 0.2.0). Deleting a deleted file
    answers 204 again, without a receipt."""
    receipt_id = await files.delete(principal.tenant, file_id, store, principal.key_id)
    return _deleted(receipt_id)


def _deleted(receipt_id: uuid.UUID | None) -> Response:
    headers = {"Deletion-Receipt": str(receipt_id)} if receipt_id else None
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)

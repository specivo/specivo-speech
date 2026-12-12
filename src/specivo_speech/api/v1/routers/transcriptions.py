"""``POST /v1/transcriptions``: create a transcription job."""

from __future__ import annotations

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from specivo_speech.api.blobs import Blobs
from specivo_speech.api.v1.idempotency import IdempotentCreate
from specivo_speech.api.v1.routers._contract import BATCH, IdempotencyKey, route
from specivo_speech.api.v1.schemas.jobs import JobResource
from specivo_speech.api.v1.security import Writer
from specivo_speech.api.v1.services import transcriptions
from specivo_speech.api.v1.settings import ApiSettings

router = APIRouter(prefix="/transcriptions", tags=["transcriptions"])

REQUEST_BODY = {
    "required": True,
    "content": {
        "application/json": {"schema": {"$ref": "#/components/schemas/TranscriptionRequest"}},
        "multipart/form-data": {
            "schema": {"$ref": "#/components/schemas/TranscriptionForm"},
            "encoding": {"options": {"contentType": "application/json"}},
        },
    },
}


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobResource,
    summary="Create a transcription job",
    **route(
        scope=BATCH,
        errors={
            400: (),
            404: (),
            408: (),
            413: ("too_large",),
            429: ("queue_full", "quota_exceeded", "rate_limited"),
            415: (),
            409: (
                "idempotency_key_reused",
                "idempotency_key_in_progress",
                "file_not_ready",
                "file_deleted",
                "file_failed",
            ),
            422: (
                "invalid_params",
                "unsupported_language",
                "language_detection_unavailable",
                "model_unavailable",
                "alignment_unavailable",
                "diarization_unavailable",
                "priority_not_allowed",
                "policy_forbids_remote",
            ),
            503: ("not_ready",),
        },
        create_body=REQUEST_BODY,
        extra_responses={
            202: {
                "description": "The job, `status: queued`.",
                "headers": {"Location": {"description": "The job: `/v1/jobs/{id}`.", "schema": {"type": "string"}}},
            }
        },
    ),
)
async def create_transcription(
    request: Request, principal: Writer, settings: ApiSettings, store: Blobs, idempotency_key: IdempotencyKey = None
) -> JSONResponse:
    """JSON with the `file_id` of an uploaded file, or `multipart/form-data` with the media (`file`)
    and the options as a JSON part (`options`) for one-call clients. The request is checked as it will
    run (the tenant's default language filled in, the model of each stage chosen from what the running
    workers have installed, see `GET /v1/capabilities`); everything that can be refused is refused here
    with 422 (503 `not_ready` while no worker that could run it is running). Answers 202 with the job, `status:
    queued`, and its `Location`; follow it there."""
    idem = IdempotentCreate(principal.tenant, transcriptions.OPERATION, idempotency_key, settings)
    answer = await transcriptions.create(request, principal, store, idem)
    return answer.response()

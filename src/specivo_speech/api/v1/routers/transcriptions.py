"""``POST /v1/transcriptions``: create a transcription job."""

from __future__ import annotations

from fastapi import APIRouter, status

from specivo_speech.api.v1.routers._contract import BATCH, IdempotencyKey, not_built, route
from specivo_speech.api.v1.schemas.jobs import JobResource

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
            413: (),
            415: (),
            409: ("idempotency_key_reused", "idempotency_key_in_progress", "file_not_ready"),
            422: (
                "invalid_params",
                "invalid_language",
                "unsupported_language",
                "model_unavailable",
                "alignment_unavailable",
                "diarization_unavailable",
            ),
        },
        request_body=REQUEST_BODY,
        idempotent_create=True,
    ),
)
async def create_transcription(idempotency_key: IdempotencyKey = None) -> JobResource:
    """JSON with the `file_id` of an uploaded file, or `multipart/form-data` with the media (`file`)
    and the options as a JSON part (`options`) for one-call clients. The request is checked as it will
    run (the tenant's default language and the default model filled in); everything that can be
    refused is refused here with 422. Answers 202 with the job, `status: queued`."""
    raise not_built()

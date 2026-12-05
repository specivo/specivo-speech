"""``POST /v1/edits``: create an edit job. Added in 0.2.0."""

from __future__ import annotations

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from specivo_speech.api.v1.idempotency import IdempotentCreate
from specivo_speech.api.v1.routers._contract import BATCH, IdempotencyKey, route
from specivo_speech.api.v1.schemas.jobs import JobResource
from specivo_speech.api.v1.security import Writer
from specivo_speech.api.v1.services import edits
from specivo_speech.api.v1.settings import ApiSettings

router = APIRouter(prefix="/edits", tags=["edits"])

REQUEST_BODY = {
    "required": True,
    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/EditRequest"}}},
}


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobResource,
    summary="Create an edit job",
    **route(
        scope=BATCH,
        errors={
            400: (),
            404: (),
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
            422: ("invalid_params", "invalid_ranges", "priority_not_allowed", "preset_unavailable"),
        },
        create_body=REQUEST_BODY,
        extra_responses={
            202: {
                "description": "The job, `type: edit`, `status: queued`.",
                "headers": {"Location": {"description": "The job: `/v1/jobs/{id}`.", "schema": {"type": "string"}}},
            }
        },
    ),
)
async def create_edit(
    request: Request, principal: Writer, settings: ApiSettings, idempotency_key: IdempotencyKey = None
) -> JSONResponse:
    """Remove parts of an uploaded file (`file_id`) by time range: `silence` (default), `beep` or `cut`,
    with `pad_ms` and `fade_ms`, into one audio output (`output`: `same` or a conversion preset). A media
    worker decodes the stream once, edits the samples, encodes, and checks the output before the job
    succeeds: every silenced range measures silent (no sample above -80 dBFS, less a guard at each edge
    for lossy codecs), every beep range holds its tone, and the length is the source's less the cuts.
    `result.output_file_ids` names the output (`role: edited`), `result.time_map` maps the source's
    timeline onto it, `result.applied` lists the ranges as they ran. With `delete_source: true` the input
    is deleted when the job succeeds (`result.deletion_receipt`). `DELETE /v1/jobs/{id}` deletes the
    output, never the input. Answers 202 with the job and its `Location`."""
    idem = IdempotentCreate(principal.tenant, edits.OPERATION, idempotency_key, settings)
    answer = await edits.create(request, principal.tenant, principal.key_id, idem)
    return answer.response()

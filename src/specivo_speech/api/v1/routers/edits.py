"""``POST /v1/edits``: create an edit job (added in 0.2.0). ``GET /v1/edits/{id}/time-map``: its
time map, also composed from an earlier file (added in 0.3.0)."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request, status
from fastapi.responses import JSONResponse

from specivo_speech.api.blobs import Blobs
from specivo_speech.api.v1.idempotency import IdempotentCreate
from specivo_speech.api.v1.routers._contract import BATCH, READ, IdempotencyKey, route
from specivo_speech.api.v1.schemas.edits import TimeMapQuery
from specivo_speech.api.v1.schemas.jobs import JobResource, TimeMap
from specivo_speech.api.v1.security import Reader, Writer
from specivo_speech.api.v1.services import edits, time_maps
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
            503: ("busy",),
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
    request: Request, principal: Writer, settings: ApiSettings, store: Blobs, idempotency_key: IdempotencyKey = None
) -> JSONResponse:
    """Remove parts of an uploaded file (`file_id`) by time range: `silence` (default), `beep` or `cut`,
    with `pad_ms` and `fade_ms`, into one audio output (`output`: `same`, a conversion preset or, since
    0.4.0, a `format` of your own), or one per channel with `channels: split` (added in 0.4.0). An
    operation may name segments of a transcript of the file instead of a range (`segment_ids` with
    `transcript_id`, added in 0.3.0). A media
    worker decodes the stream once, edits the samples, encodes, and checks the output before the job
    succeeds: every silenced range measures silent (no sample above -80 dBFS, less a guard at each edge
    for lossy codecs), every beep range holds its tone, and the length is the source's less the cuts.
    `result.output_file_ids` names the output or outputs (`role: edited`), `result.time_map` maps the source's
    timeline onto it, `result.applied` lists the ranges as they ran. With `delete_source: true` the input
    is deleted when the job succeeds (`result.deletion_receipt`). With `retime_transcript_id` (added in
    0.4.0) the job also makes the transcript of the output from a transcript of the file, without what was
    said in the edited ranges (`result.retimed_transcript_id`). `DELETE /v1/jobs/{id}` deletes the
    outputs and that new transcript, never the input. `GET /v1/edits/{id}/time-map` returns the
    time map again, also from an earlier file of a chain of edits. Answers 202 with the job and its `Location`."""
    idem = IdempotentCreate(principal.tenant, edits.OPERATION, idempotency_key, settings)
    answer = await edits.create(request, principal.tenant, principal.key_id, idem, store)
    return answer.response()


TimeMapOptions = Annotated[TimeMapQuery, Query()]


@router.get(
    "/{job_id}/time-map",
    response_model=TimeMap,
    summary="Get an edit's time map",
    **route(scope=READ, errors={404: (), 409: ("job_active",), 422: ("invalid_params",)}, query=True),
)
async def get_edit_time_map(principal: Reader, job_id: uuid.UUID, options: TimeMapOptions) -> dict[str, Any]:
    """The edit's time map (format `speech-time-map` v1, as in `result.time_map`): from its input's
    timeline onto its output's. With `relative_to=<file id>`, from that earlier file instead: when the
    input was made from it by conversions and edits, their maps are composed in order (`job_ids` lists
    them). A moment cut by any step maps to that step's cut point. 404 for a job that is not an edit or
    ended without output; 409 `job_active` while it is queued or running. Added in 0.3.0."""
    return await time_maps.time_map(principal.tenant, job_id, options.relative_to)

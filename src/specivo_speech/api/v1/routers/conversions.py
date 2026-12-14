"""``POST /v1/conversions``: create a conversion job. Added in 0.2.0."""

from __future__ import annotations

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse

from specivo_speech.api.blobs import Blobs
from specivo_speech.api.v1.idempotency import IdempotentCreate
from specivo_speech.api.v1.routers._contract import BATCH, IdempotencyKey, route
from specivo_speech.api.v1.schemas.jobs import JobResource
from specivo_speech.api.v1.security import Writer
from specivo_speech.api.v1.services import conversions
from specivo_speech.api.v1.settings import ApiSettings

router = APIRouter(prefix="/conversions", tags=["conversions"])

REQUEST_BODY = {
    "required": True,
    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ConversionRequest"}}},
}


@router.post(
    "",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobResource,
    summary="Create a conversion job",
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
            422: ("invalid_params", "priority_not_allowed", "preset_unavailable"),
        },
        create_body=REQUEST_BODY,
        extra_responses={
            202: {
                "description": "The job, `type: conversion`, `status: queued`.",
                "headers": {"Location": {"description": "The job: `/v1/jobs/{id}`.", "schema": {"type": "string"}}},
            }
        },
    ),
)
async def create_conversion(
    request: Request, principal: Writer, settings: ApiSettings, store: Blobs, idempotency_key: IdempotencyKey = None
) -> JSONResponse:
    """Convert one audio stream of an uploaded file (`file_id`) to a preset: `playback` (Opus in WebM or Ogg),
    `playback-aac` (AAC-LC in M4A), `recognition` (FLAC 16 kHz mono) or `archive` (lossless FLAC), or to a
    `format` of your own (codec, container, sample rate, bit rate; added in 0.4.0), with optional `channels`,
    `loudness`, `stream` and a clip (`start_ms`, `end_ms`). A media worker writes the outputs and checks each
    one (format, decoded duration, expected duration) before the job succeeds; `result.output_file_ids` names
    them (`role: converted`), `result.time_map` maps the source's timeline onto them. `DELETE /v1/jobs/{id}`
    deletes the outputs, never the input. Answers 202 with the job and its `Location`."""
    idem = IdempotentCreate(principal.tenant, conversions.OPERATION, idempotency_key, settings)
    answer = await conversions.create(request, principal.tenant, principal.key_id, idem, store)
    return answer.response()

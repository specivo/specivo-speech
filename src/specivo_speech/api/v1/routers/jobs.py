"""``/v1/jobs``: status, list, cancel, retry, delete, history and the transcript of any job."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from fastapi.responses import JSONResponse, Response

from specivo_speech.api.blobs import Blobs
from specivo_speech.api.v1.routers._contract import BATCH, READ, route
from specivo_speech.api.v1.routers.deletion_receipts import RECEIPT_HEADER
from specivo_speech.api.v1.routers.transcripts import (
    TRANSCRIPT_200,
    TRANSCRIPT_410,
    TRANSCRIPT_422,
    TRANSCRIPT_RENDER_ERRORS,
    TranscriptOptions,
    send,
)
from specivo_speech.api.v1.schemas.jobs import JobEventList, JobEventQuery, JobList, JobListQuery, JobResource
from specivo_speech.api.v1.security import Reader, Writer
from specivo_speech.api.v1.services import jobs, transcripts
from specivo_speech.api.v1.settings import ApiSettings
from specivo_speech.transcript.v1 import Transcript

router = APIRouter(prefix="/jobs", tags=["jobs"])

_LOCATION = {"Location": {"description": "The job: `/v1/jobs/{id}`.", "schema": {"type": "string"}}}


@router.get("", response_model=JobList, summary="List jobs", **route(scope=READ, errors={400: (), 422: ()}, query=True))
async def list_jobs(principal: Reader, settings: ApiSettings, query: Annotated[JobListQuery, Query()]) -> JobList:
    """The tenant's jobs, newest first by id (UUID v7: approximately creation order). With `type`
    or `status` a page may be short, even empty, while `next_cursor` is set."""
    return await jobs.list_jobs(principal.tenant, query, settings)


@router.get(
    "/{job_id}", response_model=JobResource, summary="Get a job", **route(scope=READ, errors={404: (), 422: ()})
)
async def get_job(principal: Reader, job_id: uuid.UUID) -> JobResource:
    return await jobs.get(principal.tenant, job_id)


@router.post(
    "/{job_id}/cancel",
    response_model=JobResource,
    summary="Cancel a job",
    **route(
        scope=BATCH,
        errors={404: (), 409: ("job_not_cancellable",), 422: ()},
        extra_responses={
            200: {"description": "The job, `cancelled`.", "headers": _LOCATION},
            202: {
                "description": "The job is running: `cancel_requested` is set; the worker stops at its next "
                "safe point and the job ends `cancelled` (a job already storing its result may still end "
                "`succeeded`).",
                "model": JobResource,
                "headers": _LOCATION,
            },
        },
    ),
)
async def cancel_job(principal: Writer, job_id: uuid.UUID) -> JSONResponse:
    """A queued job is `cancelled` at once (200); a cancelled one answers 200 again. A running job
    answers 202. A finished job: 409 `job_not_cancellable`. The input file is kept."""
    return (await jobs.cancel(principal.tenant, job_id)).response()


@router.post(
    "/{job_id}/retry",
    response_model=JobResource,
    summary="Retry a failed job",
    **route(
        scope=BATCH,
        errors={
            404: (),
            409: ("job_not_retryable",),
            413: ("too_large",),
            422: (),
            429: ("queue_full", "quota_exceeded", "rate_limited"),
        },
        extra_responses={200: {"description": "The job, `queued` again.", "headers": _LOCATION}},
    ),
)
async def retry_job(principal: Writer, settings: ApiSettings, store: Blobs, job_id: uuid.UUID) -> JSONResponse:
    """Back to `queued` with the same request and fresh attempts. Only a `failed` job whose input
    file still exists; else 409 `job_not_retryable`. Admitted again like a new job (added in 0.3.0):
    the tenant's queue limits and audio quotas apply."""
    return (await jobs.retry(principal.tenant, job_id, settings, store)).response()


@router.delete(
    "/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a job",
    **route(
        scope=BATCH,
        errors={404: (), 409: ("job_active", "file_in_use"), 422: ()},
        extra_responses={204: {"description": "Deleted.", "headers": RECEIPT_HEADER}},
    ),
)
async def delete_job(principal: Writer, store: Blobs, job_id: uuid.UUID) -> Response:
    """Delete the job, its events, its transcript and its output files (a conversion's or an edit's
    `result.output_file_ids`: marked `deleted`, their content removed, with their recognition audio). The
    input file is a resource of its own and stays. A queued or running job: 409 `job_active` (cancel it
    first). An output that a queued or running job reads: 409 `file_in_use` (added in 0.2.0).
    `Deletion-Receipt` names the receipt (added in 0.2.0; since 0.3.0 also when no outputs went with the
    job: the receipt then lists the job)."""
    receipt_id = await jobs.delete(principal.tenant, job_id, store, principal.key_id)
    headers = {"Deletion-Receipt": str(receipt_id)} if receipt_id else None
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=headers)


@router.get(
    "/{job_id}/events",
    response_model=JobEventList,
    summary="A job's history",
    **route(scope=READ, errors={400: (), 404: (), 422: ()}, query=True),
)
async def list_job_events(
    principal: Reader, job_id: uuid.UUID, query: Annotated[JobEventQuery, Query()]
) -> JobEventList:
    """Oldest first (a history reads forward). `after_id` reads on from the last event you have.
    No content: ids, codes, counts, durations."""
    return await jobs.events(principal.tenant, job_id, query)


@router.get(
    "/{job_id}/transcript",
    response_model=Transcript,
    summary="The transcript of a job",
    **route(
        scope=READ,
        errors={
            404: (),
            409: ("transcript_not_ready", "transcript_unavailable"),
            410: TRANSCRIPT_410,
            422: TRANSCRIPT_422,
            **TRANSCRIPT_RENDER_ERRORS,
        },
        query=True,
        extra_responses={200: TRANSCRIPT_200},
    ),
)
async def get_job_transcript(
    principal: Reader, store: Blobs, settings: ApiSettings, job_id: uuid.UUID, options: TranscriptOptions
) -> Response:
    """The same as `GET /v1/transcripts/{result.transcript_id}`; of an edit (added in 0.4.0), the
    transcript it re-timed (`result.retimed_transcript_id`). 409 `transcript_not_ready` while the
    job is queued or running (retryable, with `Retry-After`); 409 `transcript_unavailable` when it
    failed or was cancelled; 410 `transcript_expired` or `transcript_deleted` once the transcript was
    deleted (added in 0.2.0)."""
    reading = transcripts.Reading(principal.tenant, store, settings)
    return send(await transcripts.of_job(reading, job_id, options))

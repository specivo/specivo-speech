"""``/v1/jobs``: status, list, cancel, retry, delete, history and the transcript of any job."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from fastapi.responses import Response

from specivo_speech.api.v1.routers._contract import (
    BATCH,
    READ,
    not_built,
    route,
)
from specivo_speech.api.v1.routers.transcripts import TRANSCRIPT_200, TranscriptOptions
from specivo_speech.api.v1.schemas.common import ListQuery
from specivo_speech.api.v1.schemas.jobs import JobEventList, JobList, JobListQuery, JobResource
from specivo_speech.transcript.v1 import Transcript

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get(
    "",
    response_model=JobList,
    summary="List jobs",
    **route(scope=READ, errors={400: (), 422: ()}),
)
async def list_jobs(query: Annotated[JobListQuery, Query()]) -> JobList:
    """The tenant's jobs, newest first (ids are UUID v7, so id order is creation order)."""
    raise not_built()


@router.get(
    "/{job_id}",
    response_model=JobResource,
    summary="Get a job",
    **route(scope=READ, errors={404: (), 422: ()}),
)
async def get_job(job_id: uuid.UUID) -> JobResource:
    raise not_built()


@router.post(
    "/{job_id}/cancel",
    response_model=JobResource,
    summary="Cancel a job",
    **route(
        scope=BATCH,
        errors={404: (), 409: ("job_not_cancellable",), 422: ()},
        extra_responses={
            202: {
                "description": "The job is running: `cancel_requested` is set and the worker stops at its next "
                "safe point, then the job is `cancelled`.",
                "model": JobResource,
            }
        },
    ),
)
async def cancel_job(job_id: uuid.UUID) -> JobResource:
    """A queued job is `cancelled` at once (200); a cancelled one answers 200 again. A running job
    answers 202 and stops at the worker's next safe point. A finished job: 409 `job_not_cancellable`.
    The input file is kept."""
    raise not_built()


@router.post(
    "/{job_id}/retry",
    response_model=JobResource,
    summary="Retry a failed job",
    **route(scope=BATCH, errors={404: (), 409: ("job_not_retryable",), 422: ()}),
)
async def retry_job(job_id: uuid.UUID) -> JobResource:
    """Back to `queued` with the same request and fresh attempts. Only a `failed` job whose input
    file still exists; else 409 `job_not_retryable`."""
    raise not_built()


@router.delete(
    "/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a job",
    **route(scope=BATCH, errors={404: (), 409: ("job_active",), 422: ()}),
)
async def delete_job(job_id: uuid.UUID) -> Response:
    """Delete the job, its events and its transcript. The input file is a resource of its own and
    stays. A queued or running job: 409 `job_active` (cancel it first)."""
    raise not_built()


@router.get(
    "/{job_id}/events",
    response_model=JobEventList,
    summary="A job's history",
    **route(scope=READ, errors={400: (), 404: (), 422: ()}),
)
async def list_job_events(job_id: uuid.UUID, query: Annotated[ListQuery, Query()]) -> JobEventList:
    """Oldest first (a history reads forward). No content: ids, codes, counts, durations."""
    raise not_built()


@router.get(
    "/{job_id}/transcript",
    response_model=Transcript,
    summary="The transcript of a job",
    **route(
        scope=READ,
        errors={404: (), 409: ("transcript_not_ready",), 422: ("invalid_params", "format_unavailable")},
        extra_responses={200: TRANSCRIPT_200},
    ),
)
async def get_job_transcript(job_id: uuid.UUID, options: TranscriptOptions) -> Response:
    """The same as `GET /v1/transcripts/{result.transcript_id}`. 409 `transcript_not_ready` while the
    job is queued or running (retryable) and when it failed or was cancelled (not retryable)."""
    raise not_built()

"""Store helpers for tests: play the worker's part without a model."""

from __future__ import annotations

import uuid
from typing import Any

from specivo_speech.blob.base import BlobStore
from specivo_speech.blob.factory import open_store
from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import jobs
from specivo_speech.store.rows import JobRow
from specivo_speech.transcript.assemble import Run, assemble
from specivo_speech.workers.transcribe_job import _finish, _write_transcript

WORKER = uuid.UUID("01900000-0000-7000-8000-000000000001")

FACTS = {
    "model": "whisper-large-v3",
    "language": "en",
    "diarize_method": "none",
    "duration_secs": 12.5,
    "transcribe_secs": 1.25,
    "device": "cpu",
}


def claim(worker_id: uuid.UUID = WORKER, lease_secs: float = 300, pools: tuple[str, ...] = ("inference",)) -> JobRow:
    with begin() as conn:
        job = jobs.claim_next(conn, pools=pools, worker_id=worker_id, lease_secs=lease_secs)
    assert job is not None, "nothing to claim"
    return job


# An engine's output: one segment with word times, as WhisperX gives it.
RAW: dict[str, Any] = {
    "result": {
        "segments": [
            {
                "start": 1.0,
                "end": 2.5,
                "text": " Good evening.",
                "text_raw": "good evening",
                "words": [
                    {"word": "Good", "start": 1.0, "end": 1.4, "score": 0.91},
                    {"word": "evening.", "start": 1.6, "end": 2.5, "score": 0.87},
                ],
            }
        ]
    },
    "detected_language": "en",
    "model_name": "large-v3",
    "duration_secs": 12.5,
}


def document(job: JobRow, raw: dict[str, Any] | None = None, **run: Any) -> dict[str, Any]:
    """The version 1 transcript the worker would write for ``raw``."""
    from datetime import UTC, datetime

    given: dict[str, Any] = {
        "transcript_id": new_id(),
        "job_id": job.id,
        "file_id": job.input_file_id or new_id(),
        "created_at": datetime.now(UTC),
        "request": (job.request or {}).get("transcription") or {},
        "model_id": "whisper-large-v3",
        "engine": "whisperx",
        "device": "cpu",
        "duration_ms": 12500,
        "transcribe_ms": 1250,
        "word_timings": "preferred",
        "word_timings_supported": True,
        "diarization": "off",
        "diarize_method": "none",
        "client_ref": job.client_ref,
        "metadata": job.metadata,
        **run,
    }
    return assemble(RAW if raw is None else raw, Run(**given))


def succeed(
    job: JobRow, store: BlobStore, raw: dict[str, Any] | None = None, worker_id: uuid.UUID = WORKER
) -> uuid.UUID:
    """Finish a claimed job as the worker does; returns the transcript's id."""
    transcript = _write_transcript(job, store.for_tenant(TenantContext(job.tenant_id)), document(job, raw))
    with begin(TenantContext(job.tenant_id)) as conn:
        _finish(conn, job, worker_id, transcript, FACTS)
    return transcript.id


def fail(job: JobRow, worker_id: uuid.UUID = WORKER, retryable: bool = False) -> jobs.FailureOutcome | None:
    tenant = TenantContext(job.tenant_id)
    failure = jobs.Failure(error={"code": "Boom", "message": "boom"}, retryable=retryable, backoff=lambda _: 0)
    with begin(tenant) as conn:
        return jobs.record_failure(conn, tenant, job.id, worker_id=worker_id, failure=failure)


def store_of(settings: Any) -> BlobStore:
    """The blob store of these settings (the API's)."""
    return open_store(settings)


def other_id() -> uuid.UUID:
    return new_id()

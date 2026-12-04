"""Store helpers for tests: play the worker's part without a model."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import jobs
from specivo_speech.store.rows import JobRow
from specivo_speech.workers.transcribe_job import Dirs, _finish, _write_transcript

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


def succeed(job: JobRow, dirs: Dirs, document: dict[str, Any], worker_id: uuid.UUID = WORKER) -> uuid.UUID:
    """Finish a claimed job as the worker does; returns the transcript's id."""
    transcript, _ = _write_transcript(job, dirs, document, FACTS)
    with begin(TenantContext(job.tenant_id)) as conn:
        _finish(conn, job, worker_id, transcript, FACTS)
    return transcript.id


def fail(job: JobRow, worker_id: uuid.UUID = WORKER, retryable: bool = False) -> jobs.FailureOutcome | None:
    tenant = TenantContext(job.tenant_id)
    failure = jobs.Failure(error={"code": "Boom", "message": "boom"}, retryable=retryable, backoff=lambda _: 0)
    with begin(tenant) as conn:
        return jobs.record_failure(conn, tenant, job.id, worker_id=worker_id, failure=failure)


def dirs_of(settings: Any) -> Dirs:
    return Dirs(uploads=Path(settings.uploads_dir), transcripts=Path(settings.transcripts_dir))


def other_id() -> uuid.UUID:
    return new_id()

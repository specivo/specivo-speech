"""One transcription job, start to finish, for the batch daemon.

The job's request carries everything decided at submission (model, language,
diarization, retention); the worker reads no settings. Only the finishing step writes
more than the stage: the job's result first (conditional on the job still being ours),
then the transcript row, a usage record, an outbox event and a job event, in one
transaction.

The job stops at safe points (``stop.check()``, before the model load and before the
transcription) when the worker asks it to: its lease was lost, or the worker is shutting
down. A model load or a transcription that has started runs to its end. After the
transcription the job is finishing: only a lost lease stops it then.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import Connection

from specivo_speech.core.errors import SourceMissing
from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.registry import model_registry as reg
from specivo_speech.store import blob_keys
from specivo_speech.store.engine import begin, commit_outcome_unknown
from specivo_speech.store.repos import files, job_events, jobs, outbox, transcripts, usage
from specivo_speech.store.repos.transcripts import NewTranscript
from specivo_speech.store.repos.usage import Usage
from specivo_speech.store.rows import FileRow, JobRow
from specivo_speech.workers.supervisor import StopSignal

log = logging.getLogger("daemon.job")

TRANSCRIPT_FORMAT_VERSION = 1


class LostClaim(Exception):
    """The job is no longer this worker's: handed to another worker, or deleted."""


@dataclass(frozen=True)
class Dirs:
    uploads: Path
    transcripts: Path


@dataclass(frozen=True)
class Plan:
    model_id: str
    language: str
    diarize_method: str


def diarize_method_for(requested: str | None, no_diarize: bool, spec: reg.ModelSpec) -> str:
    """The requested method, else derived from ``no_diarize``; 'none' when the model can't."""
    method = requested or ("none" if no_diarize else "pyannote")
    return method if method in spec.diarization else "none"


def _input(conn: Connection, tenant: TenantContext, job: JobRow) -> FileRow:
    file = files.get(conn, tenant, job.input_file_id) if job.input_file_id else None
    if file is None or file.status != "ready" or not file.blob_key:
        raise SourceMissing("the job's input file is gone")
    return file


def _source_path(file: FileRow, dirs: Dirs) -> Path:
    path = blob_keys.local_path(dirs.uploads, file.blob_key or "")
    if not path.exists():
        raise SourceMissing(f"source content is missing for file {file.id}")
    return path


def _stage(tenant: TenantContext, job: JobRow, worker_id: uuid.UUID, stage: str, data: dict[str, Any]) -> None:
    with begin(tenant) as conn:
        if not jobs.set_stage(conn, tenant, job.id, worker_id=worker_id, stage=stage):
            raise LostClaim(str(job.id))
        job_events.add(conn, tenant, job.id, stage, data)


def _write_transcript(
    job: JobRow, dirs: Dirs, document: dict[str, Any], facts: dict[str, Any]
) -> tuple[NewTranscript, Path]:
    """Store the document as a blob (via a temporary name); the row is written later."""
    transcript_id = new_id()
    key = blob_keys.transcript(TenantContext(job.tenant_id), transcript_id)
    target = blob_keys.local_path(dirs.transcripts, key)
    target.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")
    partial = target.with_name(target.name + ".part")
    partial.write_bytes(content)
    partial.replace(target)
    new = NewTranscript(
        id=transcript_id,
        job_id=job.id,
        blob_key=key,
        size=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
        format_version=TRANSCRIPT_FORMAT_VERSION,
        languages=[facts["language"]],
        duration_ms=int((facts["duration_secs"] or 0) * 1000),
        segment_count=len(document.get("segments") or []),
    )
    return new, target


def _finish(
    conn: Connection, job: JobRow, worker_id: uuid.UUID, transcript: NewTranscript, facts: dict[str, Any]
) -> None:
    """The job's one finishing transaction: result, transcript row, usage, outbox, event.

    The job's update comes first: when the job is no longer ours (handed on, or deleted
    meanwhile) nothing else is written, and no foreign key error hides that.
    """
    tenant = TenantContext(job.tenant_id)
    result = {"transcript_id": str(transcript.id), **facts}
    if not jobs.succeed(conn, tenant, job.id, worker_id=worker_id, result=result):
        raise LostClaim(str(job.id))
    transcripts.create(conn, tenant, transcript)
    usage.add(
        conn,
        tenant,
        Usage(
            kind="transcription",
            key_id=job.key_id,
            job_id=job.id,
            model_id=facts["model"],
            audio_ms=transcript.duration_ms or 0,
            compute_ms=int(facts["transcribe_secs"] * 1000),
            device=facts["device"],
        ),
    )
    outbox.add(
        conn,
        tenant,
        event_type="job.succeeded",
        subject_id=job.id,
        payload={"job_id": str(job.id), "transcript_id": str(transcript.id)},
    )
    job_events.add(conn, tenant, job.id, "succeeded", {"transcript_id": str(transcript.id)})


def _release_source(tenant: TenantContext, job: JobRow, file: FileRow, dirs: Dirs) -> None:
    """After success: drop the uploaded content when the request's retention says so.

    The job has succeeded (committed) already: a failure here is logged, never reported
    as the job's failure.
    """
    if (job.request.get("retention") or {}).get("source") != "delete_on_success":
        return
    try:
        with begin(tenant) as conn:
            files.mark_deleted(conn, tenant, file.id)
        blob_keys.remove_local(dirs.uploads, file.blob_key or "")
    except Exception as exc:
        log.warning("Job %s succeeded, but its source could not be released: %s", job.id, exc)


def process(job: JobRow, manager: Any, worker_id: uuid.UUID, dirs: Dirs, stop: StopSignal | None = None) -> None:
    """Run a claimed job to success. Raises on failure (the caller records it), and
    ``StopRequested`` when it stopped at a safe point."""
    from specivo_speech.media.probe import duration_seconds
    from specivo_speech.transcript.builder import build_transcript_json

    stop = stop or StopSignal()
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        file = _input(conn, tenant, job)
    source = _source_path(file, dirs)
    request = job.request
    stop.check()
    spec = manager.ensure(request.get("model") or reg.DEFAULT_MODEL_ID)
    plan = Plan(
        model_id=spec.id,
        language=reg.resolve_language(spec, request.get("language")),
        diarize_method=diarize_method_for(request.get("diarize_method"), bool(request.get("no_diarize")), spec),
    )
    duration = duration_seconds(source)
    stop.check()
    _stage(tenant, job, worker_id, "transcribing", {"model": plan.model_id, "language": plan.language})
    started = time.monotonic()
    raw = manager.transcribe(plan.model_id, source, plan.language, plan.diarize_method)
    transcribe_secs = time.monotonic() - started
    # Finishing: a shutdown lets it store the result (with a bounded extra grace); a
    # lost lease stops it here, before anything is written.
    stop.finishing.set()
    stop.check_lease()
    document = build_transcript_json(
        raw=raw,
        file_id=str(job.id),
        original_name=file.filename or "",
        language=plan.language,
        no_diarize=plan.diarize_method == "none",
        device=manager._device,
        transcribe_secs=transcribe_secs,
        recording_datetime=request.get("recording_datetime"),
        compute_type=manager._compute_type,
        model_id=plan.model_id,
        diarize_method=plan.diarize_method,
    )
    facts = {
        "model": plan.model_id,
        "language": plan.language,
        "diarize_method": plan.diarize_method,
        "duration_secs": duration,
        "transcribe_secs": round(transcribe_secs, 3),
        "device": manager._device,
    }
    transcript, target = _write_transcript(job, dirs, document, facts)
    try:
        with begin(tenant) as conn:
            _finish(conn, job, worker_id, transcript, facts)
    except BaseException as exc:
        if commit_outcome_unknown(exc):
            log.warning("Job %s: the connection broke while finishing; transcript %s kept", job.id, target.name)
        else:
            target.unlink(missing_ok=True)
        raise
    _release_source(tenant, job, file, dirs)
    log.info("Job %s succeeded in %.1fs (model=%s language=%s)", job.id, transcribe_secs, plan.model_id, plan.language)

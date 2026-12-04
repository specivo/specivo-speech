"""The recognition part of a transcription job, for a worker of the ``inference`` pool.

The job reads the ``recognition`` audio a media worker made from its input
(``workers.media_job``), or the input itself when that is recognition audio; when there
is none (the copy was deleted meanwhile), or the copy's content is gone, it hands the
job over to the ``media`` pool first (a hand-over like any other, counted against the
limit). The engines only ever read that audio, never the upload itself.

The job's plan (``jobs.plan``, ``pipeline.planner.Plan``) carries every model decided
at submission, its request (``{"transcription": {...}}``) the options (word timings,
diarization, retention); the worker reads no routing settings and ignores keys it does
not know. A job without a plan fails at once (``invalid_request``). Only the finishing step writes
more than the stage: the job's result first (conditional on the job still being ours),
then the transcript row, a usage record, an outbox event and a job event, in one
transaction.

The recognition runs through the stage runner (``workers.inference``): voice activity
and the chunk planner, recognition, alignment and diarization as stage adapters. The
job's stages are recorded on its row; each finished stage is kept as a checkpoint that
a later attempt of the same job restores instead of running it again. ``assemble``
(``pipeline.assemble``) then makes the final segments, which the transcript is built from.

The job stops at safe points (``stop.check()``, before each stage, after the model load
and between retries) when the worker asks it to: its lease was lost, its cancel was
requested, or the worker is shutting down. A model load or a transcription that has
started runs to its end. After the transcription the job is finishing: a lost lease or a cancel stops it
once more before anything is stored (a shutdown does not); a cancel later than that ends
the job ``succeeded``.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from sqlalchemy import Connection

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobNotFound, BlobStore, TenantBlobs
from specivo_speech.core import pools
from specivo_speech.core.errors import SourceMissing
from specivo_speech.core.ids import id_time, new_id
from specivo_speech.core.settings import load_engine_settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.engines import recognition_audio
from specivo_speech.pipeline import planner
from specivo_speech.pipeline.assemble import assemble as assemble_segments
from specivo_speech.pipeline.languages import Detection, DetectionPolicy
from specivo_speech.pipeline.planner import Plan
from specivo_speech.stages.types import AudioRef, StageName, VadOptions
from specivo_speech.store.engine import begin, commit_outcome_unknown
from specivo_speech.store.repos import files, job_events, jobs, outbox, transcripts, usage
from specivo_speech.store.repos.transcripts import NewTranscript
from specivo_speech.store.repos.usage import Usage
from specivo_speech.store.rows import FileRow, JobRow
from specivo_speech.transcript import build, storage, v1
from specivo_speech.workers import inference
from specivo_speech.workers.steps import LostClaim, hand_over, input_file, remove_quietly
from specivo_speech.workers.supervisor import StopSignal

log = logging.getLogger("daemon.job")

TRANSCRIPT_FORMAT_VERSION = v1.VERSION

__all__ = ["LostClaim", "Settings", "process"]


@dataclass(frozen=True)
class Settings:
    """The job's transcription settings as stored at submission; unknown keys ignored."""

    word_timings: str
    source_retention: str

    @classmethod
    def of(cls, job: JobRow) -> Settings:
        given = _mapping(job.request.get("transcription"))
        return cls(
            word_timings=given.get("word_timings") or "preferred",
            source_retention=_mapping(given.get("retention")).get("source") or "keep",
        )


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


# A preferred stage the plan could not give a model: the job's warning.
_UNAVAILABLE_WARNINGS = {
    "alignment": ("alignment_unavailable", "no aligner is installed for the language; the words have no times"),
    "diarization": ("diarization_unavailable", "no speaker separation model is installed"),
}


def plan_warnings(job_plan: Plan) -> list[dict[str, Any]]:
    """A warning for each preferred stage the plan found no model for."""
    out = []
    for stage, (code, message) in _UNAVAILABLE_WARNINGS.items():
        if job_plan.stages()[stage].status == planner.UNAVAILABLE:
            out.append({"code": code, "stage": stage, "message": message})
    return out


class _CopyLost(Exception):
    """The content of the input's recognition copy is gone (the input is still there)."""


@contextmanager
def _source(blobs: TenantBlobs, file: FileRow, stop: StopSignal, *, copy: bool) -> Generator[Path]:
    """The recognition audio as a local file for the engines (a copy from object
    storage in the daemon's scratch directory, removed when the block ends; the blob's
    own file on a local store). A stop request ends the copy between chunks. Missing
    content: ``_CopyLost`` for a copy made from the input, ``SourceMissing`` for the
    input itself."""
    with ExitStack() as stack:
        try:  # only the copy-out: nothing the engines raise is taken for missing content
            path = stack.enter_context(blobs.materialise(file.blob_key or "", stop.check))
        except BlobNotFound as exc:
            if copy:
                raise _CopyLost(str(file.id)) from exc
            raise SourceMissing(f"source content is missing for file {file.id}") from exc
        yield path


def _write_transcript(job: JobRow, blobs: TenantBlobs, document: dict[str, Any]) -> NewTranscript:
    """Store the document as a blob (atomically); the row is written later."""
    transcript_id = uuid.UUID(document["id"])
    key = blob_keys.transcript(blobs.tenant, transcript_id)
    encoded = storage.encode(document)
    stored = blobs.put_bytes(key, encoded.content)
    return NewTranscript(
        id=transcript_id,
        job_id=job.id,
        blob_key=key,
        size=stored.size,
        sha256=stored.sha256,
        json_bytes=encoded.json_bytes,
        format_version=TRANSCRIPT_FORMAT_VERSION,
        languages=[lang["code"] for lang in document["languages"]],
        duration_ms=document["source"]["duration_ms"],
        segment_count=document["stats"]["segment_count"],
    )


def _finish(
    conn: Connection, job: JobRow, worker_id: uuid.UUID, transcript: NewTranscript, facts: dict[str, Any]
) -> None:
    """The job's one finishing transaction: result, transcript row, usage, outbox, event.

    The job's update comes first: when the job is no longer ours (handed on, or deleted
    meanwhile) nothing else is written, and no foreign key error hides that.
    """
    tenant = TenantContext(job.tenant_id)
    result = {"transcript_id": str(transcript.id), **{k: v for k, v in facts.items() if k != "warnings"}}
    if not jobs.succeed(conn, tenant, job.id, worker_id=worker_id, result=result):
        raise LostClaim(str(job.id))
    if facts.get("warnings"):
        jobs.set_warnings(conn, tenant, job.id, facts["warnings"])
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


def _release_source(blobs: TenantBlobs, job: JobRow, file: FileRow) -> None:
    """After success: drop the uploaded content, and its recognition audio, when the
    request's retention says so, and no other queued or running job reads the file (the
    last of them releases it, when its own retention says so).

    The job has succeeded (committed) already: a failure here is logged, never reported
    as the job's failure.
    """
    if Settings.of(job).source_retention != "delete_on_success":
        return
    tenant = blobs.tenant
    try:
        with begin(tenant) as conn:
            # FOR UPDATE: waits for a job being created from the file, so the check sees it.
            files.get(conn, tenant, file.id, lock="update")
            files.derived_copies(conn, tenant, file.id, lock="update")  # and from one of its copies
            if jobs.reads_file(conn, tenant, file.id):
                log.info("Job %s succeeded; its source stays for the other jobs that read it", job.id)
                return
            files.mark_deleted(conn, tenant, file.id)
            keys = [file.blob_key or "", *files.delete_copies(conn, tenant, file.id)]
        for key in keys:
            blobs.delete(key)
    except Exception as exc:
        log.warning("Job %s succeeded, but its source could not be released: %s", job.id, exc)


def process(job: JobRow, manager: Any, worker_id: uuid.UUID, store: BlobStore, stop: StopSignal | None = None) -> None:
    """Run a claimed job to success. Raises on failure (the caller records it), and
    ``StopRequested`` when it stopped at a safe point."""
    stop = stop or StopSignal()
    tenant = TenantContext(job.tenant_id)
    blobs = store.for_tenant(tenant)
    with begin(tenant) as conn:
        file = input_file(conn, tenant, job)
        audio = file if file.role == "recognition" else files.recognition_copy(conn, tenant, file.id)
    if audio is None:
        _to_media(job, worker_id)
    running = inference.Job(job, worker_id, blobs, stop)
    try:
        with _source(blobs, audio, stop, copy=audio is not file) as source:
            outcome = _recognise(running, manager, _Audio(source, _duration_secs(audio)), store.scratch_dir)
    except _CopyLost:
        _to_media(job, worker_id, lost=audio)
    # Finishing: a shutdown lets it store the result (with a bounded extra grace); a
    # lost lease or a cancel stops it here, before anything is written.
    stop.finishing.set()
    stop.check_finishing()
    document = _document(job, file, manager, outcome)
    transcript = _write_transcript(job, blobs, document)
    try:
        with begin(tenant) as conn:
            _finish(conn, job, worker_id, transcript, outcome.facts)
    except BaseException as exc:
        if commit_outcome_unknown(exc):
            log.warning("Job %s: the connection broke while finishing; transcript %s kept", job.id, transcript.id)
        else:
            remove_quietly(blobs, transcript.blob_key)
        raise
    inference.drop_work(blobs, job.id)
    _release_source(blobs, job, file)
    log.info(
        "Job %s succeeded in %.1fs (model=%s language=%s)",
        job.id,
        outcome.transcribe_secs,
        outcome.plan.recognizer,
        outcome.language,
    )


def _to_media(job: JobRow, worker_id: uuid.UUID, lost: FileRow | None = None) -> NoReturn:
    """No recognition audio: the job goes to the media pool to be prepared first (a
    hand-over, counted against ``MAX_HANDOVERS``). ``lost``: a copy whose content is
    gone; it is marked deleted in the same transaction, so the media worker makes a
    new one."""
    tenant = TenantContext(job.tenant_id)
    with begin(tenant) as conn:
        if lost is not None:
            files.mark_deleted(conn, tenant, lost.id)
        outcome = hand_over(conn, job, worker_id, pools.MEDIA)
    if lost is not None:
        log.warning(
            "Job %s: the content of recognition audio %s is gone; it goes back to the media pool", job.id, lost.id
        )
    else:
        log.info("Job %s has no recognition audio (any more); it goes back to the media pool", job.id)
    raise outcome


def _duration_secs(audio: FileRow) -> float | None:
    """The audio's duration from its probe, when known."""
    duration_ms = (audio.media or {}).get("duration_ms")
    return duration_ms / 1000 if isinstance(duration_ms, int | float) else None


@dataclass(frozen=True)
class _Outcome:
    plan: Plan
    language: str
    output: build.Output
    transcribe_secs: float
    facts: dict[str, Any]


@dataclass(frozen=True)
class _Audio:
    path: Path  # local copy of the recognition audio
    duration: float | None  # seconds, from its probe


def _audio_ref(audio: _Audio) -> AudioRef:
    """The recognition audio for the stages: its probed duration, else its header's."""
    known = _ms(audio.duration) if audio.duration is not None else recognition_audio.duration_ms(audio.path)
    return AudioRef(path=audio.path, duration_ms=known)


def _recognise(job: inference.Job, manager: Any, audio: _Audio, scratch: Path | None) -> _Outcome:
    """The job's stages through the runner (the model is loaded inside, untimed)."""
    job_plan = Plan.from_json(job.row.plan)
    planned = inference.stages(job_plan, manager, _audio_ref(audio), vad_options(), detection_policy())
    result = inference.run(job, planned, _audio_ref(audio), scratch)
    record = result.record(StageName.RECOGNITION)
    transcribe_secs = (record.duration_ms or 0) / 1000 if record is not None else 0.0
    segments = assemble_segments(result.state, punctuated=job_plan.punctuation.status == planner.IN_RECOGNITION)
    detection = result.state.detection
    alignment = result.record(StageName.ALIGNMENT)
    warnings = [
        *plan_warnings(job_plan),
        *(detection.warnings if detection is not None else ()),
        *result.warnings,
        *inference.uncovered_alignment(job_plan, alignment is not None and alignment.status == "ok", segments),
    ]
    language = (detection.language if detection is not None else None) or job_plan.language
    diarized = job_plan.diarization.status == planner.PLANNED
    facts = {
        "model": job_plan.recognizer,
        "language": language,
        "diarize_method": job_plan.diarization.model if diarized else "none",
        "duration_secs": audio.duration,
        "transcribe_secs": round(transcribe_secs, 3),
        "device": manager.device,
        "warnings": warnings,
    }
    output = build.Output(
        segments=segments,
        chunks=result.state.chunks,
        recognized=result.state.recognized or (),
        records=result.records,
        warnings=warnings,
        stage_fields={"language_id": _language_id_fields(job_plan, detection)},
    )
    return _Outcome(plan=job_plan, language=language, output=output, transcribe_secs=transcribe_secs, facts=facts)


def _language_id_fields(job_plan: Plan, detection: Detection | None) -> dict[str, Any]:
    """What the transcript's ``language_id`` stage says besides its record."""
    fields: dict[str, Any] = {}
    if job_plan.candidates:
        fields["candidates"] = list(job_plan.candidates)
    if detection is not None:
        fields["detected"] = [{"code": code, "share": share} for code, share in detection.shares]
    return fields


def detection_policy() -> DetectionPolicy:
    """The deployment's language identification settings (``LANGUAGE_*``)."""
    engine = load_engine_settings()
    return DetectionPolicy(
        uncertain_share=engine.language_uncertain_share,
        mixed_share=engine.language_mixed_share,
        min_run_ms=engine.language_min_run_ms,
        min_confidence=engine.language_min_confidence,
        island_ms=engine.language_island_ms,
        island_confidence=engine.language_island_confidence,
        max_languages=engine.max_languages,
    )


def vad_options() -> VadOptions:
    """The deployment's voice activity settings (``VAD_*``)."""
    engine = load_engine_settings()
    return VadOptions(
        min_speech_ms=engine.vad_min_speech_ms,
        min_silence_ms=engine.vad_min_silence_ms,
        threshold=engine.vad_threshold,
        speech_pad_ms=engine.vad_speech_pad_ms,
    )


def _ms(seconds: float) -> int:
    """Seconds to whole milliseconds, never negative."""
    return max(0, round(seconds * 1000))


def _devices(manager: Any) -> dict[str, str]:
    """The device each stage that runs on this worker used."""
    device = manager.device
    diarize = getattr(manager, "diarize_device", None) or device
    return {"vad": "cpu", "recognition": device, "alignment": device, "diarization": diarize}


def _document(job: JobRow, file: FileRow, manager: Any, outcome: _Outcome) -> dict[str, Any]:
    """The version 1 transcript of this run, validated by its models as it is built."""
    duration = outcome.facts["duration_secs"]
    transcript_id = new_id()
    run = build.Run(
        transcript_id=transcript_id,
        job_id=job.id,
        file_id=file.id,
        created_at=id_time(transcript_id),
        request=dict(_mapping(job.request.get("transcription"))),
        word_timings=Settings.of(job).word_timings,
        duration_ms=_ms(duration) if duration is not None else None,
        devices=_devices(manager),
        client_ref=job.client_ref,
        metadata=job.metadata,
    )
    return build.build(run, outcome.output)

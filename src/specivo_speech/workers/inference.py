"""The inference worker's part of a transcription: the job's stages through the runner.

``run`` plans the stages for the job's model, gives the runner a journal on the job's
row and the blob store (``StoreJournal``) and returns what the runner gave. In this
release every engine is wrapped whole (``engines.whole``): recognition is the one stage
that runs; voice activity, language identification, alignment, diarization and
punctuation are recorded as done inside it (``ok``, ``in_recognition``) or skipped
(``not_requested``, ``unavailable``, ``not_needed``).

Checkpoints are blobs under the job's work prefix (``t/<tenant>/work/<job>/<stage>.json``).
They survive the job's own retries, hand-backs and lease recovery: a later attempt
restores every stage that finished with the same models and options. They end with the
job: the worker deletes them when the job succeeds, fails for good or is cancelled (the
blob sweep removes whatever is left once the job is neither queued nor running), and a
retry through the API clears the stage records, so a retried job starts again from its
first stage.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobNotFound, TenantBlobs
from specivo_speech.core.tenant import TenantContext
from specivo_speech.engines.whole import EngineHost, WholeEngineRecognizer
from specivo_speech.pipeline.drivers import Route
from specivo_speech.pipeline.records import (
    IN_RECOGNITION,
    NOT_NEEDED,
    NOT_REQUESTED,
    UNAVAILABLE,
    StageRecord,
    records_of,
)
from specivo_speech.pipeline.runner import NotRun, PlannedStage, Runner, RunResult
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.registry.model_registry import ModelSpec
from specivo_speech.stages.types import AudioRef, Chunk, DiarizeOptions, RecognizeOptions, StageName
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import job_events, jobs
from specivo_speech.store.rows import JobRow
from specivo_speech.workers.steps import LostClaim, job_scratch
from specivo_speech.workers.supervisor import StopSignal

log = logging.getLogger("daemon.inference")

# The least time between two progress writes of one job.
PROGRESS_EVERY_SECS = 2.0


@dataclass(frozen=True)
class Choice:
    """What the job runs: the model, the language (``auto`` to detect), whether words
    are wanted and the model times them, and whether speakers are separated."""

    spec: ModelSpec
    language: str
    word_timings: str  # required, preferred, off
    word_timings_supported: bool
    diarization: str  # required, preferred, off
    diarize: bool


@dataclass
class StoreJournal:
    """The runner's journal on the job's row (``jobs.stages``, ``stage``, ``progress``),
    its events and its work blobs. Every row write is conditional on the job being this
    worker's: ``LostClaim`` otherwise."""

    job: JobRow
    worker_id: uuid.UUID
    blobs: TenantBlobs
    clock: Callable[[], float] = time.monotonic
    _last_progress: float = field(default=float("-inf"))

    @property
    def _tenant(self) -> TenantContext:
        return TenantContext(self.job.tenant_id)

    def previous(self) -> Mapping[str, StageRecord]:
        return records_of(self.job.stages)

    def record(
        self, records: Sequence[StageRecord], current: str | None, progress: float, event: tuple[str, dict] | None
    ) -> None:
        update = jobs.StagesUpdate(stages=[r.to_json() for r in records], stage=current, progress=progress)
        with begin(self._tenant) as conn:
            if not jobs.set_stages(conn, self._tenant, self.job.id, worker_id=self.worker_id, update_=update):
                raise LostClaim(str(self.job.id))
            if event is not None:
                job_events.add(conn, self._tenant, self.job.id, event[0], event[1])
        self._last_progress = self.clock()

    def progress(self, progress: float) -> None:
        """At most every ``PROGRESS_EVERY_SECS``; a failed write is only logged (the
        next one, or the stage's end, writes it again)."""
        now = self.clock()
        if now - self._last_progress < PROGRESS_EVERY_SECS:
            return
        self._last_progress = now
        try:
            with begin(self._tenant) as conn:
                ours = jobs.set_progress(conn, self._tenant, self.job.id, worker_id=self.worker_id, progress=progress)
        except Exception as exc:
            log.debug("Job %s: progress not written: %s", self.job.id, str(exc).strip()[:200])
            return
        if not ours:
            raise LostClaim(str(self.job.id))

    def _key(self, stage: str) -> str:
        return blob_keys.work(self._tenant, self.job.id, f"{stage}.json")

    def save_checkpoint(self, stage: str, data: bytes) -> None:
        """Raises on a store error (the runner logs it and goes on)."""
        self.blobs.put_bytes(self._key(stage), data)

    def load_checkpoint(self, stage: str) -> bytes | None:
        """None when there is none or the store cannot give it (the stage runs again)."""
        try:
            return self.blobs.read_bytes(self._key(stage))
        except BlobNotFound:
            return None
        except Exception as exc:
            log.warning("Job %s: checkpoint of stage %s unreadable: %s", self.job.id, stage, str(exc).strip()[:200])
            return None


def whole_engine_plan(choice: Choice, recognizer: WholeEngineRecognizer) -> list[PlannedStage]:
    """Today's engines: recognition runs; the other stages are done inside it or skipped."""
    done_inside = NotRun(IN_RECOGNITION, status="ok")
    language = None if choice.language == "auto" else choice.language
    options = RecognizeOptions(
        word_timings=choice.word_timings != "off",
        speakers=DiarizeOptions() if choice.diarize else None,
    )
    route = Route(recognizer, model_id=choice.spec.id, language=language, load=recognizer.load)
    return [
        PlannedStage(StageName.VAD, not_run=done_inside),
        PlannedStage(StageName.LANGUAGE_ID, not_run=NotRun(NOT_NEEDED) if language else done_inside),
        PlannedStage(StageName.RECOGNITION, routes=(route,), options=options),
        PlannedStage(StageName.ALIGNMENT, not_run=_inside_or(choice.word_timings, choice.word_timings_supported)),
        PlannedStage(StageName.DIARIZATION, not_run=_inside_or(choice.diarization, choice.diarize)),
        PlannedStage(
            StageName.PUNCTUATION,
            not_run=done_inside if recognizer.capabilities().punctuates else NotRun(UNAVAILABLE),
        ),
    ]


def _inside_or(wanted: str, done: bool) -> NotRun:
    if wanted == "off":
        return NotRun(NOT_REQUESTED)
    return NotRun(IN_RECOGNITION, status="ok") if done else NotRun(UNAVAILABLE)


@dataclass(frozen=True)
class Job:
    """A claimed job as the stages see it."""

    row: JobRow
    worker_id: uuid.UUID
    blobs: TenantBlobs
    stop: StopSignal


def run(job: Job, host: EngineHost, choice: Choice, audio: AudioRef, scratch_base: Path | None) -> RunResult:
    """The job's stages on ``audio``; raises what the runner raises."""
    recognizer = WholeEngineRecognizer(host, choice.spec)
    plan = whole_engine_plan(choice, recognizer)
    language = None if choice.language == "auto" else choice.language
    state = PipelineState(audio=audio, chunks=(Chunk(0, 0, audio.duration_ms, language=language),))
    with job_scratch(scratch_base, job.row.id) as scratch:
        runner = Runner(
            job_id=str(job.row.id),
            journal=StoreJournal(job.row, job.worker_id, job.blobs),
            stop=job.stop,
            scratch_dir=scratch,
            last_attempt=job.row.attempts + 1 >= job.row.max_attempts,
        )
        return runner.run(plan, state)


def drop_work(blobs: TenantBlobs, job_id: uuid.UUID) -> None:
    """Remove the job's work blobs (best effort: the blob sweep removes what is left)."""
    try:
        blobs.delete_prefix(blob_keys.work_prefix(blobs.tenant, job_id))
    except Exception as exc:
        log.warning("Job %s: its work blobs stay for the blob sweep: %s", job_id, str(exc).strip()[:200])

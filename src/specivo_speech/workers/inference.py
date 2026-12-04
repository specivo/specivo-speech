"""The inference worker's part of a transcription: the job's stages through the runner.

``run`` plans the stages for the job's model, gives the runner a journal on the job's
row and the blob store (``StoreJournal``) and returns what the runner gave. The plan
(``plan``):

- ``vad``: one voice activity pass (``silero-vad``) over the file; the chunk planner
  then cuts the chunks at its pauses, no longer than the recogniser takes
  (``pipeline.chunking``), each routed to the requested language;
- ``language_id``: ``not_needed`` when the language is given; otherwise the recogniser
  finds it (``ok``, ``in_recognition``) until the detection stage exists;
- ``recognition``: the job's model over the chunks;
- ``alignment``: the wav2vec2 aligner, unless the recogniser times words itself
  (``in_recognition``) or the request turned word timings off;
- ``diarization``: pyannote when the request wants speakers and the worker has a
  diarizer (a Hugging Face token), ``unavailable`` otherwise;
- ``punctuation``: done by the recogniser (``in_recognition``) or ``unavailable``.

Alignment and diarization are ``required`` or ``preferred`` as the request says.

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
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobNotFound, TenantBlobs
from specivo_speech.core.tenant import TenantContext
from specivo_speech.engines import align, diarize, recognition_audio, silero
from specivo_speech.engines.host import Kind
from specivo_speech.pipeline.chunking import ChunkPlanner, ChunkPolicy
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
from specivo_speech.stages.errors import PermanentStageError
from specivo_speech.stages.types import (
    AudioRef,
    DiarizeOptions,
    RecognizeOptions,
    Requirement,
    StageName,
    VadOptions,
)
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import job_events, jobs
from specivo_speech.store.rows import JobRow
from specivo_speech.workers.steps import LostClaim, job_scratch
from specivo_speech.workers.supervisor import StopSignal

log = logging.getLogger("daemon.inference")

# The least time between two progress writes of one job.
PROGRESS_EVERY_SECS = 2.0
# Chunks for a recogniser that names no limit.
DEFAULT_MAX_CHUNK_MS = 30_000


@dataclass(frozen=True)
class Choice:
    """What the job runs: the model, the language (``auto`` to detect), whether words
    are wanted and the model times them, whether speakers are separated, and the
    deployment's voice activity options."""

    spec: ModelSpec
    language: str
    word_timings: str  # required, preferred, off
    word_timings_supported: bool
    diarization: str  # required, preferred, off
    diarize: bool
    vad: VadOptions = field(default_factory=VadOptions)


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


class ModelHost(Protocol):
    """The worker's adapters as a plan uses them (``engines.host.ModelHost``)."""

    def adapter(self, kind: Kind, model_id: str | None = None) -> Any: ...

    def load(self, kind: Kind, model_id: str | None = None) -> None: ...

    def can_diarize(self) -> bool: ...


def plan(choice: Choice, host: ModelHost, audio: AudioRef) -> list[PlannedStage]:
    """The job's stages: voice activity and the chunk planner, recognition, then
    alignment, diarization and punctuation as the request and the recogniser need them."""
    model_id = choice.spec.id
    recognizer = host.adapter("recognizer", model_id)
    caps = recognizer.capabilities()
    language = None if choice.language == "auto" else choice.language
    chunk_policy = ChunkPolicy(max_chunk_ms=caps.max_chunk_ms or DEFAULT_MAX_CHUNK_MS, language=language)
    planner = ChunkPlanner(chunk_policy, partial(recognition_audio.read_pcm, audio.path))
    return [
        PlannedStage(
            StageName.VAD,
            routes=(_route(host, "vad", silero.MODEL_ID),),
            options=choice.vad,
            then=planner,
        ),
        PlannedStage(StageName.LANGUAGE_ID, not_run=NotRun(NOT_NEEDED) if language else NotRun(IN_RECOGNITION, "ok")),
        PlannedStage(
            StageName.RECOGNITION,
            routes=(_route(host, "recognizer", model_id, model_id=model_id),),
            options=RecognizeOptions(word_timings=choice.word_timings != "off"),
        ),
        _alignment(choice, host, caps.native_word_timings),
        _diarization(choice, host),
        PlannedStage(
            StageName.PUNCTUATION, not_run=NotRun(IN_RECOGNITION, "ok") if caps.punctuates else NotRun(UNAVAILABLE)
        ),
    ]


def _route(host: ModelHost, kind: Kind, record_id: str, model_id: str | None = None) -> Route:
    """``record_id`` names the model in the stage record; ``model_id`` is what the host loads."""
    return Route(host.adapter(kind, model_id), model_id=record_id, load=partial(host.load, kind, model_id))


def _alignment(choice: Choice, host: ModelHost, native: bool) -> PlannedStage:
    if choice.word_timings == "off":
        return PlannedStage(StageName.ALIGNMENT, not_run=NotRun(NOT_REQUESTED))
    if native:
        return PlannedStage(StageName.ALIGNMENT, not_run=NotRun(IN_RECOGNITION, "ok"))
    return PlannedStage(
        StageName.ALIGNMENT,
        routes=(_route(host, "aligner", align.MODEL_ID),),
        requirement=_requirement(choice.word_timings),
    )


def _diarization(choice: Choice, host: ModelHost) -> PlannedStage:
    if choice.diarization == "off":
        return PlannedStage(StageName.DIARIZATION, not_run=NotRun(NOT_REQUESTED))
    if not choice.diarize:
        if choice.diarization == "required":
            raise PermanentStageError("diarization_unavailable", "no diarizer on this worker")
        return PlannedStage(StageName.DIARIZATION, not_run=NotRun(UNAVAILABLE))
    return PlannedStage(
        StageName.DIARIZATION,
        routes=(_route(host, "diarizer", diarize.MODEL_ID),),
        options=DiarizeOptions(),
        requirement=_requirement(choice.diarization),
    )


def _requirement(wanted: str) -> Requirement:
    return "required" if wanted == "required" else "preferred"


@dataclass(frozen=True)
class Job:
    """A claimed job as the stages see it."""

    row: JobRow
    worker_id: uuid.UUID
    blobs: TenantBlobs
    stop: StopSignal


def run(job: Job, host: ModelHost, choice: Choice, audio: AudioRef, scratch_base: Path | None) -> RunResult:
    """The job's stages on ``audio``; raises what the runner raises."""
    stages = plan(choice, host, audio)
    state = PipelineState(audio=audio, chunks=())
    with job_scratch(scratch_base, job.row.id) as scratch:
        runner = Runner(
            job_id=str(job.row.id),
            journal=StoreJournal(job.row, job.worker_id, job.blobs),
            stop=job.stop,
            scratch_dir=scratch,
            last_attempt=job.row.attempts + 1 >= job.row.max_attempts,
        )
        return runner.run(stages, state)


def drop_work(blobs: TenantBlobs, job_id: uuid.UUID) -> None:
    """Remove the job's work blobs (best effort: the blob sweep removes what is left)."""
    try:
        blobs.delete_prefix(blob_keys.work_prefix(blobs.tenant, job_id))
    except Exception as exc:
        log.warning("Job %s: its work blobs stay for the blob sweep: %s", job_id, str(exc).strip()[:200])

"""The inference worker's part of a transcription: the job's stages through the runner.

``run`` turns the job's plan (``pipeline.planner.Plan``, decided at submit and stored on
the job) into the runner's stages, gives the runner a journal on the job's row and the
blob store (``StoreJournal``) and returns what the runner gave. The stages
(``stages``):

- ``vad``: one voice activity pass with the plan's model over the file; the chunk
  planner then cuts the chunks at its pauses, no longer than the shortest window of the
  plan's recognisers (``pipeline.chunking``), each routed to the plan's language when
  it is given;
- ``language_id``: ``not_needed`` when the language is given; otherwise the plan's
  detector identifies the file (three samples) or every chunk (``code_switching:
  segments``), and ``pipeline.languages`` routes each chunk to the language it decided.
  A plan made before this stage existed detects inside the recogniser
  (``ok``, ``in_recognition``);
- ``recognition``: the plan's recogniser of each chunk's language, one recogniser after
  the other;
- ``alignment``: the aligner with the plan's model per language, unless the recogniser
  times words itself (``in_recognition``), the request turned word timings off
  (``not_requested``) or no aligner was available (``unavailable``). With word timings
  ``preferred``, the segments of a language without an aligner keep no words
  (``uncovered_alignment`` gives their warning);
- ``diarization``: the plan's diarizer, ``not_requested`` or ``unavailable``;
- ``punctuation``: done by the recogniser (``in_recognition``) or ``unavailable``.

Alignment and diarization are ``required`` or ``preferred`` as the request said.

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
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from specivo_speech.blob import keys as blob_keys
from specivo_speech.blob.base import BlobNotFound, TenantBlobs
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.tenant import TenantContext
from specivo_speech.engines import align, recognition_audio
from specivo_speech.engines.pool import Kind
from specivo_speech.pipeline import planner
from specivo_speech.pipeline.chunking import ChunkPlanner, ChunkPolicy
from specivo_speech.pipeline.drivers import Route
from specivo_speech.pipeline.languages import DetectionPolicy, LanguageAssigner
from specivo_speech.pipeline.planner import Plan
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
from specivo_speech.registry.catalogue import primary
from specivo_speech.stages.types import (
    AudioRef,
    DiarizeOptions,
    LanguageIdOptions,
    RecognizeOptions,
    RecognizerCapabilities,
    RecSegment,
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
# With ``code_switching: segments`` pauses are joined into chunks only up to this length,
# so a change of language more often falls between two chunks (each is detected and
# routed on its own). It costs more recognition time: Whisper pads each chunk to 30 s.
SWITCHING_JOIN_MS = 10_000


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
            log.debug("Job %s: progress not written: %s", self.job.id, safe_error(exc))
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
            log.warning("Job %s: checkpoint of stage %s unreadable: %s", self.job.id, stage, safe_error(exc))
            return None


class ModelPool(Protocol):
    """The worker's adapters as a plan uses them (``engines.pool.ModelPool``)."""

    def expect(self, model_ids: Iterable[str]) -> None: ...

    def adapter(self, kind: Kind, model_id: str | None = None) -> Any: ...

    def recognizer_capabilities(self, model_id: str) -> RecognizerCapabilities: ...

    def aligner(self, models: Mapping[str, str], *, skip_uncovered: bool = False) -> Any: ...

    def load(self, kind: Kind, model_id: str | None = None) -> None: ...


# How a plan's stage status shows in the stage record when the stage does not run.
_NOT_RUN: dict[str, NotRun] = {
    planner.IN_RECOGNITION: NotRun(IN_RECOGNITION, "ok"),
    planner.NOT_NEEDED: NotRun(NOT_NEEDED),
    planner.UNAVAILABLE: NotRun(UNAVAILABLE),
    planner.NOT_REQUESTED: NotRun(NOT_REQUESTED),
}


def stages(
    job_plan: Plan, pool: ModelPool, audio: AudioRef, vad: VadOptions, detection: DetectionPolicy | None = None
) -> list[PlannedStage]:
    """The job's stages: voice activity and the chunk planner, language identification,
    recognition, then alignment, diarization and punctuation as the plan says. The pool
    learns the job's models first, so it unloads others before them while the job runs."""
    pool.expect(job_plan.models())
    language = None if job_plan.language == planner.AUTO else job_plan.language
    windows = [pool.recognizer_capabilities(m).max_chunk_ms for m in job_plan.recognizers()]
    join_ms = SWITCHING_JOIN_MS if job_plan.code_switching == "segments" else None
    max_chunk_ms = min(w or DEFAULT_MAX_CHUNK_MS for w in windows)
    chunk_policy = ChunkPolicy(max_chunk_ms=max_chunk_ms, language=language, join_ms=join_ms)
    chunker = ChunkPlanner(chunk_policy, partial(recognition_audio.read_pcm, audio.path))
    vad_id = job_plan.vad.model or ""
    return [
        PlannedStage(StageName.VAD, routes=(_route(pool, "vad", vad_id),), options=vad, then=chunker),
        _language_id(job_plan, pool, detection or DetectionPolicy()),
        PlannedStage(
            StageName.RECOGNITION,
            routes=_recognition_routes(job_plan, pool),
            options=RecognizeOptions(word_timings=job_plan.alignment.mode != "off", candidates=job_plan.candidates),
        ),
        _alignment(job_plan.alignment, pool),
        _diarization(job_plan.diarization, pool),
        _not_run(StageName.PUNCTUATION, job_plan.punctuation),
    ]


def _language_id(job_plan: Plan, pool: ModelPool, policy: DetectionPolicy) -> PlannedStage:
    """Detection is preferred: when it fails the job goes on with ``language_id_failed``,
    every chunk goes to the main recogniser, which detects the language itself (within the
    candidates)."""
    choice = job_plan.language_id
    if choice.status != planner.PLANNED or not choice.model:
        return _not_run(StageName.LANGUAGE_ID, choice)
    per_chunk = job_plan.code_switching == "segments"
    return PlannedStage(
        StageName.LANGUAGE_ID,
        routes=(_route(pool, "recognizer", choice.model),),
        options=LanguageIdOptions(candidates=job_plan.candidates, per_chunk=per_chunk),
        then=LanguageAssigner(policy, per_chunk=per_chunk),
        requirement="preferred",
    )


def _recognition_routes(job_plan: Plan, pool: ModelPool) -> tuple[Route, ...]:
    """The main recogniser first (it takes every language no other route claims), then
    one route per other recogniser with the languages routed to it."""
    routed: dict[str, list[str]] = {}
    for lang, model_id in (job_plan.recognition.models or {}).items():
        if model_id != job_plan.recognizer:
            routed.setdefault(model_id, []).append(lang)
    main = _route(pool, "recognizer", job_plan.recognizer)
    others = [replace(_route(pool, "recognizer", m), languages=tuple(langs)) for m, langs in routed.items()]
    return (main, *others)


def _route(pool: ModelPool, kind: Kind, model_id: str) -> Route:
    return Route(pool.adapter(kind, model_id), model_id=model_id, load=partial(pool.load, kind, model_id))


def _not_run(stage: StageName, choice: planner.Choice) -> PlannedStage:
    return PlannedStage(stage, not_run=_NOT_RUN.get(choice.status, NotRun(UNAVAILABLE)))


def _alignment(choice: planner.Choice, pool: ModelPool) -> PlannedStage:
    if choice.status != planner.PLANNED or not choice.models:
        return _not_run(StageName.ALIGNMENT, choice)
    models = dict(choice.models)
    # One model: the record names it; several (the language is detected): the adapter.
    record_id = next(iter(models.values())) if len(models) == 1 else align.MODEL_ID
    # The aligner of a known language loads before the stage is timed (``preload``).
    aligner = pool.aligner(models, skip_uncovered=choice.mode != "required")
    route = Route(aligner, model_id=record_id, load=aligner.preload)
    return PlannedStage(StageName.ALIGNMENT, routes=(route,), requirement=_requirement(choice.mode))


def _diarization(choice: planner.Choice, pool: ModelPool) -> PlannedStage:
    if choice.status != planner.PLANNED or not choice.model:
        return _not_run(StageName.DIARIZATION, choice)
    return PlannedStage(
        StageName.DIARIZATION,
        routes=(_route(pool, "diarizer", choice.model),),
        options=DiarizeOptions(),
        requirement=_requirement(choice.mode),
    )


def _requirement(wanted: str | None) -> Requirement:
    return "required" if wanted == "required" else "preferred"


@dataclass(frozen=True)
class Job:
    """A claimed job as the stages see it."""

    row: JobRow
    worker_id: uuid.UUID
    blobs: TenantBlobs
    stop: StopSignal


def run(
    job: Job, planned: list[PlannedStage], audio: AudioRef, scratch_base: Path | None, device: str = ""
) -> RunResult:
    """The job's stages (``stages``) on ``audio``; raises what the runner raises.
    ``device``: the worker's, for the stage metrics."""
    state = PipelineState(audio=audio, chunks=())
    with job_scratch(scratch_base, job.row.id) as scratch:
        runner = Runner(
            job_id=str(job.row.id),
            journal=StoreJournal(job.row, job.worker_id, job.blobs),
            stop=job.stop,
            scratch_dir=scratch,
            last_attempt=job.row.attempts + 1 >= job.row.max_attempts,
            device=device,
        )
        return runner.run(planned, state)


def uncovered_alignment(job_plan: Plan, alignment_ok: bool, segments: Sequence[RecSegment]) -> list[dict[str, Any]]:
    """``word_timings_unavailable`` for each language whose segments got no words because
    no aligner is installed for it (the alignment ran for the others), with the number
    of its segments."""
    choice = job_plan.alignment
    if not alignment_ok or choice.status != planner.PLANNED or choice.mode == "required":
        return []
    covered = choice.models or {}
    counts = Counter(
        s.language
        for s in segments
        if s.words is None
        and s.word_source != "native"
        and s.text.strip()
        and s.language
        and s.language not in covered
        and primary(s.language) not in covered
    )
    return [
        {
            "code": "word_timings_unavailable",
            "stage": "alignment",
            "language": language,
            "segments": count,
            "message": f"No aligner is installed for {language}; its segments have no word times.",
        }
        for language, count in sorted(counts.items())
    ]


def drop_work(blobs: TenantBlobs, job_id: uuid.UUID) -> None:
    """Remove the job's work blobs (best effort: the blob sweep removes what is left)."""
    try:
        blobs.delete_prefix(blob_keys.work_prefix(blobs.tenant, job_id))
    except Exception as exc:
        log.warning("Job %s: its work blobs stay for the blob sweep: %s", job_id, safe_error(exc))

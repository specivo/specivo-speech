"""The stage runner: a job's planned stages in order, with checkpoints, retries in place,
cancellation and progress.

For each planned stage:

1. **Not run** (the plan says why): recorded ``skipped``, or ``ok`` with reason
   ``in_recognition`` when the recogniser did the stage's work itself.
2. **Done by an earlier attempt** of the same job: its record is ``ok`` with the same
   ``key`` (schema, models, adapters, routes, options) and its checkpoint reads back:
   the output is restored (``stage_restored``) and the stage does not run again.
3. **Run:** a safe point (``stop.check()``), the route's model is loaded (not
   timed; with several routes each loads in its turn), ``stage_started``, then the
   stage's driver. A ``TransientStageError`` is retried in place (``RetryPolicy``; a
   stop request ends the wait at once; ``ResourceExhausted`` halves the batch size
   first; ``stage_retry`` each time). The output is written as a checkpoint, then recorded ``ok`` (``stage_finished``).
4. **Failed:** the stage is recorded ``failed`` (``stage_finished``); a ``required``
   stage then raises ``StageFailed`` from the error (the job's
   failure is classified by it). A ``preferred`` stage is recorded ``failed`` with a
   warning and the job goes on without its output, except for a transient failure
   while the job has attempts left: that one raises too, so the job's own retry runs
   it again (with every stage before it restored from its checkpoint).

``StageStopped`` (the worker's stop request) passes through untouched, from anywhere.
The runner knows nothing of the database or the blob store: the worker gives it a
``Journal``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from specivo_speech.core import metrics, tracing
from specivo_speech.core.error_text import safe_error
from specivo_speech.pipeline.drivers import DRIVERS, Carry, Route, RouteLoadFailed, halve_batch
from specivo_speech.pipeline.records import FAILED, StageRecord
from specivo_speech.pipeline.retry import RetryPolicy
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.registry.catalogue import ModelEntry
from specivo_speech.stages import codec
from specivo_speech.stages.errors import (
    PermanentStageError,
    ResourceExhausted,
    StageFailed,
    StageStopped,
    TransientStageError,
)
from specivo_speech.stages.types import Requirement, StageName

log = logging.getLogger("daemon.pipeline")

# The share of the whole each stage stands for in the job's progress (of the stages
# that run).
WEIGHTS: dict[StageName, float] = {
    StageName.VAD: 0.05,
    StageName.LANGUAGE_ID: 0.05,
    StageName.RECOGNITION: 0.6,
    StageName.ALIGNMENT: 0.1,
    StageName.DIARIZATION: 0.15,
    StageName.PUNCTUATION: 0.05,
}


@dataclass(frozen=True)
class NotRun:
    """Why a planned stage does not run: ``status`` ``skipped``, or ``ok`` when the
    recogniser did its work (``reason`` ``in_recognition``)."""

    reason: str
    status: str = "skipped"


@dataclass(frozen=True)
class PlannedStage:
    """One stage of the plan: run by ``routes`` with ``options`` (the stage's options
    type: ``VadOptions``, the language candidates, ``RecognizeOptions``,
    ``DiarizeOptions``), or not run (``not_run``).

    ``then`` is a core step on the state after the stage's output is in it, whether the
    stage ran or was restored (the chunk planner after voice activity). Its ``repr`` is
    part of the key, so it must name everything that changes its result."""

    stage: StageName
    routes: tuple[Route, ...] = ()
    options: Any = None
    requirement: Requirement = "required"
    not_run: NotRun | None = None
    then: Callable[[PipelineState], PipelineState] | None = None

    def key(self) -> str:
        """The stage's own part of its checkpoint key: the schema, the models, adapters,
        routes and options, or why it does not run. The runner chains it with what came
        before (``chain``), so a checkpoint is reused only on the same inputs.

        No model weight revision is in it (``AdapterInfo.version`` is None for the whole
        engines): new weights under the same model id would reuse a checkpoint. That is
        harmless while a checkpoint lives only as long as its job; add the revision when
        the catalogue gives one."""
        parts: list[Any] = [codec.SCHEMA, str(self.stage), repr(self.options)]
        if self.not_run is not None:
            parts.append([self.not_run.status, self.not_run.reason])
        if self.then is not None:
            parts.append(repr(self.then))
        for route in self.routes:
            info = route.adapter.info()
            parts.append([route.model_id, info.name, info.version, route.language, route.chunks])
            if route.languages is not None:
                parts.append(list(route.languages))
        return _digest(json.dumps(parts, default=str).encode("utf-8"))


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def chain(before: str, planned: PlannedStage) -> str:
    """The stage's checkpoint key: its own key after everything before it (``before``
    folds in the key and the output of every earlier stage)."""
    return _digest(f"{before}|{planned.key()}".encode())


def after(key: str, output_digest: str | None) -> str:
    """What a later stage's key builds on: this stage's key and the digest of its output
    (None for a stage without output)."""
    return _digest(f"{key}|{output_digest or '-'}".encode())


class Stopper(Protocol):
    """The worker's stop request, as the runner uses it (``StopSignal``)."""

    def is_set(self) -> bool: ...

    def check(self) -> None: ...

    def wait(self, timeout: float) -> bool: ...


class Journal(Protocol):
    """Where the runner keeps what it did (the worker writes it to the job and the blob
    store). Every write is conditional on the job still being this worker's."""

    def previous(self) -> Mapping[str, StageRecord]:
        """The records an earlier attempt left, by stage."""
        ...

    def record(
        self, records: Sequence[StageRecord], current: str | None, progress: float, event: tuple[str, dict] | None
    ) -> None:
        """All records, the stage running now, the progress, and an event, together."""
        ...

    def progress(self, progress: float) -> None:
        """The progress alone (called often; the journal throttles the writes)."""
        ...

    def save_checkpoint(self, stage: str, data: bytes) -> None: ...

    def load_checkpoint(self, stage: str) -> bytes | None:
        """None when there is none (or it cannot be read)."""
        ...


@dataclass(frozen=True)
class RunResult:
    state: PipelineState
    records: tuple[StageRecord, ...]
    warnings: tuple[dict[str, Any], ...] = ()

    def record(self, stage: StageName) -> StageRecord | None:
        return next((r for r in self.records if r.stage == stage), None)


@dataclass
class _Context:
    """The ``StageContext`` the runner gives an adapter."""

    job_id: str
    scratch_dir: Path
    stop: Stopper
    on_report: Callable[[float], None]
    deadline: float | None = None

    def report(self, progress: float) -> None:
        self.on_report(min(max(progress, 0.0), 1.0))

    def cancelled(self) -> bool:
        return self.stop.is_set()

    def check(self) -> None:
        self.stop.check()


@dataclass
class Runner:
    """Runs one job's plan. ``last_attempt``: the job has no attempt left after this one
    (a preferred stage's transient failure then ends ``failed`` instead of a retry)."""

    job_id: str
    journal: Journal
    stop: Stopper
    scratch_dir: Path
    last_attempt: bool = True
    # The worker's device, for the stage metrics (``speech_stage_*``).
    device: str = ""
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    clock: Callable[[], float] = time.monotonic
    _records: list[StageRecord] = field(default_factory=list)
    _warnings: list[dict[str, Any]] = field(default_factory=list)
    _plan: Sequence[PlannedStage] = ()

    def run(self, plan: Sequence[PlannedStage], state: PipelineState) -> RunResult:
        earlier = self.journal.previous()
        self._plan = plan
        self._records = self._initial(plan, earlier)
        self.journal.record(self._records, None, self._progress(), None)
        try:
            state = self._stages(plan, state, earlier)
        except BaseException:
            self._reset_running()
            raise
        return RunResult(state=state, records=tuple(self._records), warnings=tuple(self._warnings))

    def _stages(self, plan: Sequence[PlannedStage], state: PipelineState, earlier: Mapping[str, StageRecord]) -> Any:
        before = ""
        for index, planned in enumerate(plan):
            key = chain(before, planned)
            if planned.not_run is not None:
                before = after(key, None)
                continue
            found = self._restore(index, planned, key, earlier.get(str(planned.stage)))
            if found is None:
                found = self._run_stage(index, planned, state, key)
            output, digest = found
            if output is not None:
                state = state.with_output(planned.stage, output)
                if planned.then is not None:
                    state = planned.then(state)
            before = after(key, digest)
        return state

    # -- records -------------------------------------------------------------

    def _initial(self, plan: Sequence[PlannedStage], earlier: Mapping[str, StageRecord]) -> list[StageRecord]:
        """The first records of this attempt. An earlier attempt's ``ok`` record stays as
        it is while its key still matches the chain of the records kept before it, so a
        crash before its restore loses nothing; the chain stops at the first stage that
        must run again (what follows it depends on that stage's new output)."""
        records, before, intact = [], "", True
        for planned in plan:
            key = chain(before, planned)
            location, vendor, region = _place_of(planned)
            record = StageRecord(
                stage=str(planned.stage),
                model=_model_of(planned),
                library=_library_of(planned),
                location=location,
                vendor=vendor,
                region=region,
            )
            if planned.not_run is not None:
                status = "ok" if planned.not_run.status == "ok" else "skipped"
                records.append(record.but(status=status, reason=planned.not_run.reason, key=key))
                before = after(key, None)
                continue
            kept = earlier.get(str(planned.stage))
            if intact and kept is not None and kept.status == "ok" and kept.key == key and kept.digest:
                records.append(kept)
                before = after(key, kept.digest)
            else:
                records.append(record)
                intact = False
        return records

    def _reset_running(self) -> None:
        """On the way out (a stop, a failure): a stage left ``running`` goes back to
        ``pending``, so a job that is no longer running shows none. Best effort."""
        if not any(r.status == "running" for r in self._records):
            return
        self._records = [r.but(status="pending", progress=None) if r.status == "running" else r for r in self._records]
        try:
            self.journal.record(self._records, None, self._progress(), None)
        except Exception as exc:  # also a lost claim: the job is no longer ours to record
            log.info("Job %s: running stage records not reset: %s", self.job_id, type(exc).__name__)

    def _set(self, index: int, record: StageRecord, event: tuple[str, dict] | None) -> None:
        self._records[index] = record
        current = record.stage if record.status == "running" else None
        self.journal.record(self._records, current, self._progress(), event)

    def _progress(self) -> float:
        """The share of the running stages' weight that is done."""
        total = done = 0.0
        for planned, record in zip(self._plan, self._records, strict=True):
            if planned.not_run is not None:
                continue
            weight = WEIGHTS[planned.stage]
            total += weight
            if record.status in ("ok", "failed"):
                done += weight
            elif record.status == "running":
                done += weight * (record.progress or 0.0)
        return round(done / total, 4) if total else 0.0

    # -- one stage -----------------------------------------------------------

    def _restore(
        self, index: int, planned: PlannedStage, key: str, earlier: StageRecord | None
    ) -> tuple[Any, str] | None:
        """The output of an earlier attempt and its digest, when that attempt finished
        the stage on the same inputs (the chained ``key``) and its checkpoint reads back."""
        if earlier is None or earlier.status != "ok" or earlier.key != key:
            return None
        try:
            data = self.journal.load_checkpoint(str(planned.stage))
        except Exception as exc:  # best effort: the stage runs again
            log.warning(
                "Job %s: the checkpoint of stage %s could not be read: %s", self.job_id, planned.stage, safe_error(exc)
            )
            data = None
        output = codec.load(planned.stage, data) if data is not None else None
        if data is None or output is None:
            log.info(
                "Job %s: the checkpoint of stage %s is gone or unreadable; it runs again", self.job_id, planned.stage
            )
            return None
        record = earlier.but(restored=True, progress=1.0, digest=_digest(data))
        self._set(index, record, ("stage_restored", {"stage": str(planned.stage)}))
        return output, _digest(data)

    def _run_stage(
        self, index: int, planned: PlannedStage, state: PipelineState, key: str
    ) -> tuple[Any | None, str | None]:
        """Run the stage; its output and the digest of its checkpoint (None, None for a
        preferred stage that failed). A model that fails to load ends the attempt before
        the stage starts: its record stays ``pending`` and the job's error names no stage.
        With several routes a later one loads inside the stage; its failure ends the
        attempt the same way (the error names no stage), not as a failure of the stage."""
        self.stop.check()
        # One route: its model loads before the stage is timed. Several (recognisers of
        # several languages): each loads when its turn comes (``drivers``).
        if len(planned.routes) == 1 and planned.routes[0].load is not None:
            planned.routes[0].load()
            self.stop.check()
        record = self._records[index].but(status="running", progress=0.0, key=key)
        started_event = {"stage": str(planned.stage), **({"model": record.model} if record.model else {})}
        self._set(index, record, ("stage_started", started_event))
        labels = (str(planned.stage), metrics.label(record.model), metrics.label(self.device))
        with tracing.span("stage", stage=labels[0], model_id=labels[1], device=labels[2]) as span:
            try:
                output, tries, elapsed = self._tries(index, planned, state)
            except StageStopped:
                raise
            except RouteLoadFailed as exc:
                raise exc.error from exc.error.__cause__
            except Exception as exc:
                span.failed(exc, _failure_code(exc))
                metrics.STAGE_FAILURES.labels(labels[0], labels[1], _failure_code(exc)).inc()
                self._failed(index, planned, exc)
                return None, None
        _observe_speed(labels, elapsed, state.audio.duration_ms)
        data = codec.dump(planned.stage, output)
        self._save(planned, data)
        duration_ms = round(elapsed * 1000)
        # A remote route opened while the stage ran now knows its region.
        location, vendor, region = _place_of(planned)
        done = self._records[index].but(
            status="ok",
            progress=1.0,
            tries=tries,
            duration_ms=duration_ms,
            digest=_digest(data),
            location=location,
            vendor=vendor,
            region=region,
        )
        finished = {"stage": str(planned.stage), "status": "ok", "tries": tries, "duration_ms": duration_ms}
        self._set(index, done, ("stage_finished", finished))
        return output, _digest(data)

    def _save(self, planned: PlannedStage, data: bytes) -> None:
        """Best effort: without its checkpoint the stage only runs again on a later attempt."""
        try:
            self.journal.save_checkpoint(str(planned.stage), data)
        except StageStopped:
            raise
        except Exception as exc:
            log.warning(
                "Job %s: the checkpoint of stage %s was not stored: %s", self.job_id, planned.stage, safe_error(exc)
            )

    def _tries(self, index: int, planned: PlannedStage, state: PipelineState) -> tuple[Any, int, float]:
        """The stage's output, the tries it took, and the seconds they ran (the waits
        between them left out)."""
        driver = DRIVERS[planned.stage]
        ctx = _Context(self.job_id, self.scratch_dir, self.stop, lambda p: self._report(index, p))
        carry = Carry()
        elapsed = 0.0
        for attempt in range(1, self.policy.tries + 1):
            started = self.clock()
            try:
                output = driver(planned.routes, planned.options, state, ctx, carry)
                return output, attempt, elapsed + self.clock() - started
            except TransientStageError as exc:
                elapsed += self.clock() - started
                if attempt == self.policy.tries:
                    raise
                self._before_retry(index, planned, exc, attempt, carry)
        raise AssertionError("RetryPolicy.tries is at least 1")

    def _before_retry(
        self, index: int, planned: PlannedStage, exc: TransientStageError, attempt: int, carry: Carry
    ) -> None:
        if isinstance(exc, ResourceExhausted):
            halve_batch(carry, exc)
        delay = self.policy.delay(attempt, exc)
        code = "resource_exhausted" if isinstance(exc, ResourceExhausted) else "transient"
        data = {"stage": str(planned.stage), "try": attempt + 1, "delay_secs": round(delay, 3), "code": code}
        self._set(index, self._records[index].but(tries=attempt), ("stage_retry", data))
        log.warning(
            "Job %s: stage %s failed (%s); try %d in %.1fs", self.job_id, planned.stage, code, attempt + 1, delay
        )
        if self.stop.wait(delay):
            self.stop.check()

    def _failed(self, index: int, planned: PlannedStage, exc: Exception) -> None:
        """Record the stage ``failed``; go on (a preferred stage, with a warning) or
        raise ``StageFailed``."""
        stage = str(planned.stage)
        goes_on = planned.requirement == "preferred" and (self.last_attempt or not isinstance(exc, TransientStageError))
        record = self._records[index].but(status="failed", reason=FAILED, progress=None)
        event = ("stage_finished", {"stage": stage, "status": "failed", "reason": FAILED})
        if not goes_on:
            try:
                self._set(index, record, event)
            except Exception as journal_error:  # the stage's own error is the one that counts
                log.warning(
                    "Job %s: the failure of stage %s was not recorded: %s",
                    self.job_id,
                    stage,
                    safe_error(journal_error),
                )
            raise StageFailed(stage, exc) from exc
        log.warning("Job %s: preferred stage %s failed (%s); going on", self.job_id, stage, type(exc).__name__)
        # A permanent failure keeps its own code (``alignment_unavailable``: no model
        # for the language), so a client can tell it from a crash.
        code = exc.code if isinstance(exc, PermanentStageError) else f"{stage}_failed"
        self._warnings.append({"code": code, "stage": stage, "message": f"The {stage} stage failed ({code})."})
        self._set(index, record, event)

    def _report(self, index: int, progress: float) -> None:
        self._records[index] = self._records[index].but(progress=round(progress, 4))
        self.journal.progress(self._progress())


def _failure_code(exc: Exception) -> str:
    """A bounded code of a stage's failure: a permanent one's own code, else its kind."""
    if isinstance(exc, PermanentStageError):
        return metrics.label(exc.code)
    if isinstance(exc, ResourceExhausted):
        return "resource_exhausted"
    return "transient" if isinstance(exc, TransientStageError) else "error"


def _observe_speed(labels: tuple[str, str, str], elapsed: float, audio_ms: int | None) -> None:
    """``speech_stage_duration_seconds`` and, on audio of known length, ``speech_stage_rtf``."""
    metrics.STAGE_SECONDS.labels(*labels).observe(elapsed)
    if audio_ms and audio_ms > 0:
        metrics.STAGE_RTF.labels(*labels).observe(elapsed / (audio_ms / 1000))


# The stage each kind of catalogue entry serves (a recogniser that detects the language
# also serves ``language_id``).
_KIND_STAGES: dict[str, StageName] = {
    "vad": StageName.VAD,
    "language_id": StageName.LANGUAGE_ID,
    "recognizer": StageName.RECOGNITION,
    "aligner": StageName.ALIGNMENT,
    "diarizer": StageName.DIARIZATION,
    "punctuator": StageName.PUNCTUATION,
}


def stages_of(entry: ModelEntry) -> list[StageName]:
    """The stages a catalogue entry can run."""
    found = [_KIND_STAGES[entry.kind]] if entry.kind in _KIND_STAGES else []
    if entry.kind == "recognizer" and entry.detects_language:
        found.append(StageName.LANGUAGE_ID)
    return found


def prime_metrics(entries: Sequence[ModelEntry], device: str) -> None:
    """``speech_stage_duration_seconds`` and ``speech_stage_rtf`` of every stage each of
    ``entries`` (the models this worker can load) runs on ``device``, at 0."""
    labels = [(str(stage), entry.id, device) for entry in entries for stage in stages_of(entry)]
    metrics.prime(metrics.STAGE_SECONDS, labels)
    metrics.prime(metrics.STAGE_RTF, labels)


def _model_of(planned: PlannedStage) -> str | None:
    models = sorted({r.model_id for r in planned.routes if r.model_id})
    return ",".join(models) if models else None


def _library_of(planned: PlannedStage) -> str | None:
    """The adapters' libraries with their versions (``faster-whisper 1.2.1``)."""
    infos = (route.adapter.info() for route in planned.routes)
    libraries = sorted({f"{i.library} {i.version}" if i.version else i.library for i in infos})
    return ",".join(libraries) if libraries else None


def _place_of(planned: PlannedStage) -> tuple[str | None, str | None, str | None]:
    """Where the stage runs, when an adapter of it is remote: ``remote``, and the vendor
    and region of the first remote route (``AdapterInfo.extra``); else all None."""
    for route in planned.routes:
        info = route.adapter.info()
        if info.location == "remote":
            extra = dict(info.extra)
            return "remote", extra.get("vendor"), extra.get("region")
    return None, None, None

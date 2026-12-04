"""The stage runner: a job's planned stages in order, with checkpoints, retries in place,
cancellation and progress.

For each planned stage:

1. **Not run** (the plan says why): recorded ``skipped``, or ``ok`` with reason
   ``in_recognition`` when the recogniser did the stage's work itself.
2. **Done by an earlier attempt** of the same job: its record is ``ok`` with the same
   ``key`` (schema, models, adapters, routes, options) and its checkpoint reads back:
   the output is restored (``stage_restored``) and the stage does not run again.
3. **Run:** a safe point (``stop.check()``), the routes' models are loaded (not
   timed), ``stage_started``, then the stage's driver. A ``TransientStageError`` is
   retried in place (``RetryPolicy``; a stop request ends the wait at once;
   ``ResourceExhausted`` halves the batch size first; ``stage_retry`` each time). The
   output is written as a checkpoint, then recorded ``ok`` (``stage_finished``).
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

from specivo_speech.pipeline.drivers import DRIVERS, Carry, Route, halve_batch
from specivo_speech.pipeline.records import FAILED, StageRecord
from specivo_speech.pipeline.retry import RetryPolicy
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.stages import codec
from specivo_speech.stages.errors import (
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
    ``DiarizeOptions``), or not run (``not_run``)."""

    stage: StageName
    routes: tuple[Route, ...] = ()
    options: Any = None
    requirement: Requirement = "required"
    not_run: NotRun | None = None

    def key(self) -> str:
        """What makes a checkpoint of this stage reusable: the same schema, models,
        adapters, routes and options."""
        parts = [codec.SCHEMA, str(self.stage), repr(self.options)]
        for route in self.routes:
            info = route.adapter.info()
            parts.append([route.model_id, info.name, info.version, route.language, route.chunks])
        digest = hashlib.sha256(json.dumps(parts, default=str).encode("utf-8")).hexdigest()
        return digest[:16]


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
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    clock: Callable[[], float] = time.monotonic
    _records: list[StageRecord] = field(default_factory=list)
    _warnings: list[dict[str, Any]] = field(default_factory=list)
    _plan: Sequence[PlannedStage] = ()

    def run(self, plan: Sequence[PlannedStage], state: PipelineState) -> RunResult:
        earlier = self.journal.previous()
        self._plan = plan
        self._records = [self._initial(p) for p in plan]
        self.journal.record(self._records, None, self._progress(), None)
        for index, planned in enumerate(plan):
            if planned.not_run is not None:
                continue
            restored = self._restore(index, planned, earlier.get(str(planned.stage)))
            if restored is not None:
                state = state.with_output(planned.stage, restored)
                continue
            output = self._run_stage(index, planned, state)
            if output is not None:
                state = state.with_output(planned.stage, output)
        return RunResult(state=state, records=tuple(self._records), warnings=tuple(self._warnings))

    # -- records -------------------------------------------------------------

    def _initial(self, planned: PlannedStage) -> StageRecord:
        record = StageRecord(stage=str(planned.stage), model=_model_of(planned))
        if planned.not_run is not None:
            status = "ok" if planned.not_run.status == "ok" else "skipped"
            return record.but(status=status, reason=planned.not_run.reason)
        return record.but(key=planned.key())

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

    def _restore(self, index: int, planned: PlannedStage, earlier: StageRecord | None) -> Any | None:
        if earlier is None or earlier.status != "ok" or earlier.key != planned.key():
            return None
        data = self.journal.load_checkpoint(str(planned.stage))
        output = codec.load(planned.stage, data) if data is not None else None
        if output is None:
            log.info(
                "Job %s: the checkpoint of stage %s is gone or unreadable; it runs again", self.job_id, planned.stage
            )
            return None
        record = earlier.but(restored=True, progress=1.0)
        self._set(index, record, ("stage_restored", {"stage": str(planned.stage)}))
        return output

    def _run_stage(self, index: int, planned: PlannedStage, state: PipelineState) -> Any | None:
        self.stop.check()
        for route in planned.routes:
            if route.load is not None:
                route.load()
                self.stop.check()
        record = self._records[index].but(status="running", progress=0.0)
        started_event = {"stage": str(planned.stage), **({"model": record.model} if record.model else {})}
        self._set(index, record, ("stage_started", started_event))
        try:
            output, tries, elapsed = self._tries(index, planned, state)
        except StageStopped:
            raise
        except Exception as exc:
            return self._failed(index, planned, exc)
        self.journal.save_checkpoint(str(planned.stage), codec.dump(planned.stage, output))
        duration_ms = round(elapsed * 1000)
        done = self._records[index].but(status="ok", progress=1.0, tries=tries, duration_ms=duration_ms)
        finished = {"stage": str(planned.stage), "status": "ok", "tries": tries, "duration_ms": duration_ms}
        self._set(index, done, ("stage_finished", finished))
        return output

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
        raise AssertionError("unreachable")

    def _before_retry(
        self, index: int, planned: PlannedStage, exc: TransientStageError, attempt: int, carry: Carry
    ) -> None:
        if isinstance(exc, ResourceExhausted):
            halve_batch(carry, planned.options)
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
                log.warning("Job %s: the failure of stage %s was not recorded: %s", self.job_id, stage, journal_error)
            raise StageFailed(stage, exc) from exc
        log.warning("Job %s: preferred stage %s failed (%s); going on", self.job_id, stage, type(exc).__name__)
        self._warnings.append({"code": f"{stage}_failed", "stage": stage, "message": f"The {stage} stage failed."})
        self._set(index, record, event)

    def _report(self, index: int, progress: float) -> None:
        self._records[index] = self._records[index].but(progress=round(progress, 4))
        self.journal.progress(self._progress())


def _model_of(planned: PlannedStage) -> str | None:
    models = sorted({r.model_id for r in planned.routes if r.model_id})
    return ",".join(models) if models else None

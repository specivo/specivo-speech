"""The stage runner with fake adapters and an in-memory journal (no database, no model)."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.pipeline.drivers import Route
from specivo_speech.pipeline.records import StageRecord
from specivo_speech.pipeline.retry import RetryPolicy
from specivo_speech.pipeline.runner import NotRun, PlannedStage, Runner, RunResult
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.queue import failures
from specivo_speech.stages import codec
from specivo_speech.stages.errors import (
    PermanentStageError,
    ResourceExhausted,
    StageFailed,
    StageStopped,
    TransientStageError,
)
from specivo_speech.stages.types import (
    AdapterInfo,
    AudioRef,
    Chunk,
    LanguageScore,
    LanguageSpan,
    RecognizedChunk,
    RecognizeOptions,
    RecognizerCapabilities,
    RecSegment,
    Region,
    Requirement,
    StageName,
    Turn,
    Word,
)

AUDIO = AudioRef(path=Path("audio.flac"), duration_ms=20_000)
CHUNKS = (Chunk(0, 0, 10_000, "en"), Chunk(1, 10_000, 20_000, "th"))


class Stop:
    """The worker's stop request; ``wait`` never sleeps (tests need no real time)."""

    def __init__(self) -> None:
        self.event = threading.Event()
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return self.event.is_set()

    def check(self) -> None:
        if self.event.is_set():
            raise StageStopped("stop")

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        return self.event.is_set()


@dataclass
class Journal:
    earlier: dict[str, StageRecord] = field(default_factory=dict)
    checkpoints: dict[str, bytes] = field(default_factory=dict)
    events: list[tuple[str, dict]] = field(default_factory=list)
    writes: list[tuple[list[StageRecord], str | None, float]] = field(default_factory=list)
    progress_seen: list[float] = field(default_factory=list)

    def previous(self) -> Mapping[str, StageRecord]:
        return self.earlier

    def record(self, records: Sequence[StageRecord], current: str | None, progress: float, event: Any) -> None:
        self.writes.append((list(records), current, progress))
        if event is not None:
            self.events.append(event)

    def progress(self, progress: float) -> None:
        self.progress_seen.append(progress)

    def save_checkpoint(self, stage: str, data: bytes) -> None:
        self.checkpoints[stage] = data

    def load_checkpoint(self, stage: str) -> bytes | None:
        return self.checkpoints.get(stage)

    @property
    def last(self) -> list[StageRecord]:
        return self.writes[-1][0]

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.events]


def _segment(chunk: Chunk, text: str) -> RecSegment:
    return RecSegment(chunk.index, chunk.start_ms + 100, chunk.start_ms + 900, text, language=chunk.language)


class Recognizer:
    """Recognises each chunk as "chunk <n>"; ``fail_after`` raises that error once, after
    yielding that many chunks."""

    def __init__(self, fail_after: tuple[int, Exception] | None = None, fail_always: Exception | None = None) -> None:
        self.calls: list[list[int]] = []
        self.batch_sizes: list[int | None] = []
        self.fail_after = fail_after
        self.fail_always = fail_always
        self.closed = 0

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake", library="fake", version="1")

    def capabilities(self) -> RecognizerCapabilities:
        return RecognizerCapabilities()

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: Any
    ) -> Iterator[RecognizedChunk]:
        self.calls.append([c.index for c in chunks])
        self.batch_sizes.append(options.batch_size)
        try:
            for n, chunk in enumerate(chunks):
                if self.fail_always is not None:
                    raise self.fail_always
                if self.fail_after is not None and n == self.fail_after[0]:
                    error, self.fail_after = self.fail_after[1], None
                    raise error
                ctx.check()
                yield RecognizedChunk(chunk.index, chunk.language, (_segment(chunk, f"chunk {chunk.index}"),))
        finally:
            self.closed += 1


class Aligner:
    def __init__(self, fail: Exception | None = None, drop_one: bool = False) -> None:
        self.languages: list[str] = []
        self.fail, self.drop_one = fail, drop_one

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="aligner", library="fake")

    def align(self, audio: AudioRef, segments: Sequence[RecSegment], language: str, *, ctx: Any) -> list[RecSegment]:
        self.languages.append(language)
        if self.fail is not None:
            raise self.fail
        out = [
            replace(s, words=(Word(s.text.split()[0], s.start_ms, s.end_ms, 0.9),), word_source="aligned")
            for s in segments
        ]
        return out[:-1] if self.drop_one else out


class Diarizer:
    def info(self) -> AdapterInfo:
        return AdapterInfo(name="diarizer", library="fake")

    def diarize(self, audio: AudioRef, options: Any, *, ctx: Any) -> list[Turn]:
        return [Turn(10_000, 20_000, "S2"), Turn(0, 10_000, "S1")]


def _runner(journal: Journal, stop: Stop | None = None, **kw: Any) -> Runner:
    policy = RetryPolicy(tries=3, base_secs=1.0, max_secs=8.0, jitter=0.0)
    return Runner(job_id="job-1", journal=journal, stop=stop or Stop(), scratch_dir=Path("."), policy=policy, **kw)


def _recognition(recognizer: Recognizer, **kw: Any) -> PlannedStage:
    return PlannedStage(StageName.RECOGNITION, routes=(Route(recognizer, model_id="fake-1"),), **kw)


def _state() -> PipelineState:
    return PipelineState(audio=AUDIO, chunks=CHUNKS)


def test_stages_run_in_order_and_skipped_ones_are_recorded() -> None:
    journal, recognizer = Journal(), Recognizer()
    plan = [
        PlannedStage(StageName.VAD, not_run=NotRun("in_recognition", status="ok")),
        PlannedStage(StageName.LANGUAGE_ID, not_run=NotRun("not_needed")),
        _recognition(recognizer),
        PlannedStage(StageName.DIARIZATION, routes=(Route(Diarizer(), model_id="spk-1"),)),
    ]
    result = _runner(journal).run(plan, _state())
    assert [s.text for s in result.state.segments or ()] == ["chunk 0", "chunk 1"]
    assert [t.speaker for t in result.state.turns or ()] == ["S1", "S2"]  # in time order
    statuses = [(r.stage, r.status, r.reason) for r in result.records]
    assert statuses == [
        ("vad", "ok", "in_recognition"),
        ("language_id", "skipped", "not_needed"),
        ("recognition", "ok", None),
        ("diarization", "ok", None),
    ]
    assert journal.kinds() == ["stage_started", "stage_finished", "stage_started", "stage_finished"]
    assert journal.writes[-1][1:] == (None, 1.0)
    assert _record(result, StageName.RECOGNITION).tries == 1
    assert set(journal.checkpoints) == {"recognition", "diarization"}
    assert journal.progress_seen and max(journal.progress_seen) <= 1.0


def test_the_running_stage_is_the_jobs_stage() -> None:
    journal = Journal()
    _runner(journal).run([_recognition(Recognizer())], _state())
    assert [current for _, current, _ in journal.writes] == [None, "recognition", None]


def test_a_transient_failure_retries_only_the_chunks_still_missing() -> None:
    journal, stop = Journal(), Stop()
    recognizer = Recognizer(fail_after=(1, TransientStageError("vendor 503")))
    result = _runner(journal, stop).run([_recognition(recognizer)], _state())
    assert recognizer.calls == [[0, 1], [1]]
    assert recognizer.closed == 2  # the failed call's generator was closed
    assert [s.text for s in result.state.segments or ()] == ["chunk 0", "chunk 1"]
    assert stop.waits == [1.0]
    retry = dict(journal.events)["stage_retry"]
    assert retry == {"stage": "recognition", "try": 2, "delay_secs": 1.0, "code": "transient"}
    assert result.records[0].tries == 2


def test_retry_after_is_honoured_and_capped() -> None:
    stop = Stop()
    recognizer = Recognizer(fail_after=(0, TransientStageError("429", retry_after=30)))
    _runner(Journal(), stop).run([_recognition(recognizer)], _state())
    assert stop.waits == [8.0]


def test_out_of_memory_halves_the_batch_size() -> None:
    recognizer = Recognizer(fail_after=(0, ResourceExhausted("out of memory", batch_size=12)))
    stage = _recognition(recognizer, options=RecognizeOptions(batch_size=12))
    _runner(Journal()).run([stage], _state())
    assert recognizer.batch_sizes == [12, 6]


def test_out_of_memory_halves_the_batch_the_recogniser_used_not_a_default() -> None:
    """A worker with WHISPER_BATCH_SIZE=4: the first retry decodes 2 at once, not 8."""
    recognizer = Recognizer(fail_after=(0, ResourceExhausted("out of memory", batch_size=4)))
    _runner(Journal()).run([_recognition(recognizer)], _state())
    assert recognizer.batch_sizes == [None, 2]


def test_out_of_memory_halves_down_to_one_then_the_stage_fails() -> None:
    recognizer = Recognizer(fail_always=ResourceExhausted("out of memory", batch_size=2))
    with pytest.raises(StageFailed) as caught:
        _runner(Journal()).run([_recognition(recognizer)], _state())
    assert isinstance(caught.value.cause, ResourceExhausted)
    assert recognizer.batch_sizes == [None, 1, 1]


def test_out_of_memory_without_a_known_batch_leaves_the_batch_alone() -> None:
    """Work that was not batched (no size in the error): nothing to halve, so the
    recogniser keeps its own size instead of a guessed one."""
    recognizer = Recognizer(fail_after=(0, ResourceExhausted("out of memory")))
    _runner(Journal()).run([_recognition(recognizer)], _state())
    assert recognizer.batch_sizes == [None, None]


class FailingInTurn(Recognizer):
    """Raises the next of ``errors`` at the first chunk of each call, until none is left."""

    def __init__(self, *errors: Exception) -> None:
        super().__init__()
        self.errors = list(errors)

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: Any
    ) -> Iterator[RecognizedChunk]:
        if self.errors:
            self.fail_after = (0, self.errors.pop(0))
        return super().recognize(audio, chunks, options, ctx=ctx)


def test_out_of_memory_without_a_batch_keeps_an_earlier_halving() -> None:
    """A batch that ran out at 8, then an unbatched error: the retry stays at 4."""
    recognizer = FailingInTurn(ResourceExhausted("out of memory", batch_size=8), ResourceExhausted("out of memory"))
    _runner(Journal()).run([_recognition(recognizer)], _state())
    assert recognizer.batch_sizes == [None, 4, 4]


def test_a_halved_batch_carries_to_the_next_recogniser_of_the_stage() -> None:
    """Recognisers taking turns share the stage's batch: once one ran out, the next one
    decodes the halved batch too (each caps it at its own size)."""
    english = Recognizer(fail_after=(0, ResourceExhausted("out of memory", batch_size=4)))
    thai = Recognizer()
    routes = (Route(english, model_id="fake-en", languages=("en",)), Route(thai, model_id="fake-th", languages=("th",)))
    _runner(Journal()).run([PlannedStage(StageName.RECOGNITION, routes=routes)], _state())
    assert english.batch_sizes == [None, 2] and thai.batch_sizes == [2]


def test_a_required_stage_failing_every_try_raises_stage_failed() -> None:
    journal = Journal()
    recognizer = Recognizer(fail_always=TransientStageError("vendor down"))
    with pytest.raises(StageFailed) as caught:
        _runner(journal).run([_recognition(recognizer)], _state())
    assert caught.value.stage == "recognition" and isinstance(caught.value.cause, TransientStageError)
    assert caught.value.__cause__ is caught.value.cause
    assert len(recognizer.calls) == 3 and "recognition" not in journal.checkpoints
    details = failures.client_error(caught.value)
    assert (details["code"], details["retryable"], details["stage"]) == ("transcription_failed", True, "recognition")


def test_a_permanent_stage_error_fails_the_job_at_once_with_its_code() -> None:
    recognizer = Recognizer(fail_always=PermanentStageError("unsupported_language", "xx"))
    with pytest.raises(StageFailed) as caught:
        _runner(Journal()).run([_recognition(recognizer)], _state())
    assert len(recognizer.calls) == 1
    assert failures.client_error(caught.value) == {
        "code": "unsupported_language",
        "message": "No installed model covers the language of the recording.",
        "retryable": False,
        "stage": "recognition",
    }
    assert failures.is_retryable(caught.value) is False


def test_an_unexpected_error_is_not_retried_in_place() -> None:
    recognizer = Recognizer(fail_always=RuntimeError("device lost"))
    with pytest.raises(StageFailed):
        _runner(Journal()).run([_recognition(recognizer)], _state())
    assert len(recognizer.calls) == 1


def _record(result: RunResult, stage: StageName) -> StageRecord:
    record = result.record(stage)
    assert record is not None
    return record


def _with_alignment(aligner: Aligner, requirement: Requirement = "preferred") -> list[PlannedStage]:
    routes = (Route(aligner, model_id="align-en", language="en"), Route(aligner, model_id="align-th", language="th"))
    return [
        _recognition(Recognizer()),
        PlannedStage(StageName.ALIGNMENT, routes=routes, requirement=requirement),
    ]


def test_alignment_runs_per_language_route() -> None:
    aligner = Aligner()
    result = _runner(Journal()).run(_with_alignment(aligner), _state())
    assert aligner.languages == ["en", "th"]
    assert all(s.words and s.word_source == "aligned" for s in result.state.segments or ())
    assert _record(result, StageName.ALIGNMENT).model == "align-en,align-th"


def test_a_preferred_stage_that_fails_is_a_warning_and_the_job_goes_on() -> None:
    journal = Journal()
    result = _runner(journal).run(_with_alignment(Aligner(fail=RuntimeError("bad model"))), _state())
    record = result.record(StageName.ALIGNMENT)
    assert record is not None and (record.status, record.reason) == ("failed", "failed")
    assert [w["code"] for w in result.warnings] == ["alignment_failed"]
    assert all(s.words is None for s in result.state.segments or ())  # the recognition's segments stay
    assert ("stage_finished", {"stage": "alignment", "status": "failed", "reason": "failed"}) in journal.events
    assert journal.writes[-1][2] == 1.0


def test_a_preferred_stage_with_a_transient_failure_is_retried_as_a_job_while_attempts_remain() -> None:
    plan = _with_alignment(Aligner(fail=TransientStageError("vendor down")))
    with pytest.raises(StageFailed):
        _runner(Journal(), last_attempt=False).run(plan, _state())
    result = _runner(Journal(), last_attempt=True).run(plan, _state())
    assert [w["code"] for w in result.warnings] == ["alignment_failed"]


def test_a_required_stage_failure_fails() -> None:
    with pytest.raises(StageFailed):
        _runner(Journal()).run(_with_alignment(Aligner(fail=RuntimeError("x")), "required"), _state())


def test_an_adapter_that_breaks_its_contract_fails_the_stage() -> None:
    with pytest.raises(StageFailed) as caught:
        _runner(Journal()).run(_with_alignment(Aligner(drop_one=True), "required"), _state())
    assert "segments" in str(caught.value.cause)


def test_a_stop_during_the_backoff_passes_through_unwrapped() -> None:
    class StopInWait(Stop):
        def wait(self, timeout: float) -> bool:
            self.event.set()
            return True

    stop = StopInWait()
    recognizer = Recognizer(fail_after=(0, TransientStageError("vendor 503")))
    with pytest.raises(StageStopped) as caught:
        _runner(Journal(), stop).run([_recognition(recognizer)], _state())
    assert not isinstance(caught.value, StageFailed) and recognizer.calls == [[0, 1]]


def test_a_stop_inside_the_adapter_closes_it_and_passes_through() -> None:
    stop = Stop()

    class StopOnProgress(Journal):
        def progress(self, progress: float) -> None:
            stop.event.set()  # the stop request arrives while the first chunk is reported

    journal, recognizer = StopOnProgress(), Recognizer()
    with pytest.raises(StageStopped):
        _runner(journal, stop).run([_recognition(recognizer)], _state())
    assert recognizer.closed == 1 and "recognition" not in journal.checkpoints


def test_the_model_load_comes_before_the_stage_and_is_followed_by_a_safe_point() -> None:
    stop, order = Stop(), []

    def load() -> None:
        order.append("load")
        stop.event.set()

    stage = PlannedStage(StageName.RECOGNITION, routes=(Route(Recognizer(), model_id="m", load=load),))
    journal = Journal()
    with pytest.raises(StageStopped):
        _runner(journal, stop).run([stage], _state())
    assert order == ["load"] and journal.kinds() == []  # never started


def test_a_later_attempt_restores_a_finished_stage_from_its_checkpoint() -> None:
    first = Journal()
    try:
        _runner(first).run(_with_alignment(Aligner(fail=RuntimeError("x")), "required"), _state())
    except StageFailed:
        pass
    done = {r.stage: r for r in first.last}
    assert done["recognition"].status == "ok" and done["alignment"].status == "failed"
    again = Journal(earlier=done, checkpoints=dict(first.checkpoints))
    recognizer, aligner = Recognizer(), Aligner()
    routes = (Route(aligner, model_id="align-en", language="en"), Route(aligner, model_id="align-th", language="th"))
    plan = [_recognition(recognizer), PlannedStage(StageName.ALIGNMENT, routes=routes)]
    result = _runner(again).run(plan, _state())
    assert recognizer.calls == []  # not run again
    assert again.kinds()[:1] == ["stage_restored"]
    restored = _record(result, StageName.RECOGNITION)
    assert restored.restored and restored.duration_ms == done["recognition"].duration_ms
    assert [s.text for s in result.state.segments or ()] == ["chunk 0", "chunk 1"]


def _finished_recognition() -> Journal:
    journal = Journal()
    _runner(journal).run([_recognition(Recognizer())], _state())
    return Journal(earlier={r.stage: r for r in journal.last}, checkpoints=dict(journal.checkpoints))


def test_a_checkpoint_of_another_model_or_options_is_not_restored() -> None:
    again = _finished_recognition()
    recognizer = Recognizer()
    other = PlannedStage(StageName.RECOGNITION, routes=(Route(recognizer, model_id="fake-2"),))
    _runner(again).run([other], _state())
    assert recognizer.calls == [[0, 1]]
    again = _finished_recognition()
    _runner(again).run([_recognition(recognizer, options=RecognizeOptions(word_timings=False))], _state())
    assert len(recognizer.calls) == 2


def test_a_missing_or_damaged_checkpoint_runs_the_stage_again() -> None:
    for damage in ({}, {"recognition": b"{not json"}, {"recognition": b'{"schema": 999, "stage": "recognition"}'}):
        again = _finished_recognition()
        again.checkpoints = dict(damage)
        recognizer = Recognizer()
        _runner(again).run([_recognition(recognizer)], _state())
        assert recognizer.calls == [[0, 1]]


@pytest.mark.parametrize(
    ("stage", "output"),
    [
        (StageName.VAD, (Region(0, 1500),)),
        (
            StageName.LANGUAGE_ID,
            (LanguageSpan(0, 0, 1500, "th", 0.8, (LanguageScore("th", 0.8), LanguageScore("en", 0.2))),),
        ),
        (
            StageName.RECOGNITION,
            (
                RecognizedChunk(
                    0,
                    "en",
                    (
                        RecSegment(
                            0,
                            0,
                            1500,
                            "Good morning.",
                            "good morning",
                            "en",
                            None,
                            (Word("Good", 0, 400, 0.91), Word("morning.", 450, 1500, None)),
                            "aligned",
                            "SPEAKER_00",
                        ),
                    ),
                ),
                RecognizedChunk(1, None, ()),
            ),
        ),
        (StageName.ALIGNMENT, (RecSegment(0, 0, 10, "hi"),)),
        (StageName.DIARIZATION, (Turn(0, 10, "S1"),)),
        (StageName.PUNCTUATION, (RecSegment(0, 0, 10, "Hi.", "hi"),)),
    ],
)
def test_every_stage_output_survives_its_checkpoint(stage: StageName, output: tuple) -> None:
    assert codec.load(stage, codec.dump(stage, output)) == output
    other = StageName.DIARIZATION if stage == StageName.VAD else StageName.VAD
    assert codec.load(other, codec.dump(stage, output)) is None


def test_retry_policy_backs_off_exponentially_with_jitter() -> None:
    policy = RetryPolicy(tries=3, base_secs=2.0, max_secs=60.0, jitter=0.5)
    error = TransientStageError("x")
    assert [policy.delay(n, error, rand=lambda: 0.0) for n in (1, 2, 3)] == [2.0, 4.0, 8.0]
    assert policy.delay(1, error, rand=lambda: 1.0) == 3.0
    assert policy.delay(1, TransientStageError("x", retry_after=-5)) == 0.0


def test_stage_records_read_back_and_skip_what_they_cannot_read() -> None:
    from specivo_speech.pipeline.records import records_of

    record = StageRecord("recognition", "ok", model="m", tries=1, duration_ms=12, key="k")
    assert records_of([record.to_json(), {"stage": "x", "unknown": 1}, "junk"]) == {
        "recognition": record,
        "x": StageRecord("x"),
    }
    assert records_of(None) == {}


# -- checkpoints are best effort, chained, and survive a crash -------------------


class BrokenStore(Journal):
    """A journal whose blob store fails: on save, on load, or both."""

    def __init__(self, save: bool = False, load: bool = False, **kw: Any) -> None:
        super().__init__(**kw)
        self.fail_save, self.fail_load = save, load

    def save_checkpoint(self, stage: str, data: bytes) -> None:
        if self.fail_save:
            raise OSError("store down")
        super().save_checkpoint(stage, data)

    def load_checkpoint(self, stage: str) -> bytes | None:
        if self.fail_load:
            raise OSError("store down")
        return super().load_checkpoint(stage)


def test_a_checkpoint_that_cannot_be_stored_leaves_the_stage_ok(caplog: pytest.LogCaptureFixture) -> None:
    journal = BrokenStore(save=True)
    result = _runner(journal).run([_recognition(Recognizer())], _state())
    assert _record(result, StageName.RECOGNITION).status == "ok"
    assert journal.checkpoints == {} and "was not stored" in caplog.text


def test_a_checkpoint_that_cannot_be_read_runs_the_stage_again() -> None:
    done = _finished_recognition()
    again = BrokenStore(load=True, earlier=done.earlier, checkpoints=done.checkpoints)
    recognizer = Recognizer()
    result = _runner(again).run([_recognition(recognizer)], _state())
    assert recognizer.calls == [[0, 1]] and not _record(result, StageName.RECOGNITION).restored


class Texts(Recognizer):
    """Recognises each chunk as ``<word> <n>``: another word, another output."""

    def __init__(self, word: str) -> None:
        super().__init__()
        self.word = word

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: Any
    ) -> Iterator[RecognizedChunk]:
        self.calls.append([c.index for c in chunks])
        for chunk in chunks:
            yield RecognizedChunk(chunk.index, chunk.language, (_segment(chunk, f"{self.word} {chunk.index}"),))


def _aligned_plan(recognizer: Recognizer, aligner: Aligner) -> list[PlannedStage]:
    routes = (Route(aligner, model_id="align-en", language="en"), Route(aligner, model_id="align-th", language="th"))
    return [
        PlannedStage(StageName.RECOGNITION, routes=(Route(recognizer, model_id="fake-1"),)),
        PlannedStage(StageName.ALIGNMENT, routes=routes),
    ]


def test_a_later_checkpoint_is_not_restored_on_top_of_an_earlier_stage_that_ran_again() -> None:
    first = Journal()
    _runner(first).run(_aligned_plan(Texts("hello"), Aligner()), _state())
    # The recognition checkpoint is gone: recognition runs again and says something else.
    again = Journal(earlier={r.stage: r for r in first.last}, checkpoints={"alignment": first.checkpoints["alignment"]})
    aligner = Aligner()
    result = _runner(again).run(_aligned_plan(Texts("goodbye"), aligner), _state())
    assert aligner.languages == ["en", "th"]  # aligned again, on the new words
    assert [s.text for s in result.state.segments or ()] == ["goodbye 0", "goodbye 1"]
    assert not _record(result, StageName.ALIGNMENT).restored


def test_the_same_output_of_an_earlier_stage_keeps_the_later_checkpoint() -> None:
    first = Journal()
    _runner(first).run(_aligned_plan(Texts("hello"), Aligner()), _state())
    again = Journal(earlier={r.stage: r for r in first.last}, checkpoints={"alignment": first.checkpoints["alignment"]})
    aligner = Aligner()
    result = _runner(again).run(_aligned_plan(Texts("hello"), aligner), _state())
    assert aligner.languages == [] and _record(result, StageName.ALIGNMENT).restored


def test_a_different_earlier_stage_changes_every_later_key() -> None:
    first, second = Journal(), Journal()
    _runner(first).run(_aligned_plan(Texts("hello"), Aligner()), _state())
    other = _aligned_plan(Texts("hello"), Aligner())
    other[0] = replace(other[0], options=RecognizeOptions(word_timings=False))
    _runner(second).run(other, _state())
    assert first.last[1].key != second.last[1].key


class CrashOnWrite(Journal):
    """A journal whose worker dies at the ``n``-th write (1-based)."""

    def __init__(self, n: int, **kw: Any) -> None:
        super().__init__(**kw)
        self.n = n

    def record(self, records: Sequence[StageRecord], current: str | None, progress: float, event: Any) -> None:
        if len(self.writes) + 1 == self.n:
            raise KeyboardInterrupt("worker killed")
        super().record(records, current, progress, event)


def test_the_first_write_keeps_finished_stages_so_a_crash_before_the_restore_loses_nothing() -> None:
    first = Journal()
    try:
        _runner(first).run(_with_alignment(Aligner(fail=RuntimeError("x")), "required"), _state())
    except StageFailed:
        pass
    # The second attempt writes its first records, then dies before restoring anything.
    crashed = CrashOnWrite(2, earlier={r.stage: r for r in first.last}, checkpoints=dict(first.checkpoints))
    with pytest.raises(KeyboardInterrupt):
        _runner(crashed).run(_with_alignment(Aligner()), _state())
    kept = {r.stage: r for r in crashed.last}
    assert kept["recognition"].status == "ok" and kept["recognition"].key == first.last[0].key
    assert kept["alignment"].status == "pending"
    # The third attempt still restores the recognition.
    third = Journal(earlier=kept, checkpoints=dict(first.checkpoints))
    recognizer = Recognizer()
    plan = _with_alignment(Aligner())
    plan[0] = _recognition(recognizer)
    result = _runner(third).run(plan, _state())
    assert recognizer.calls == [] and _record(result, StageName.RECOGNITION).restored


def test_a_stop_resets_the_running_stage_to_pending() -> None:
    stop = Stop()

    class Stops(Recognizer):
        def recognize(self, audio: AudioRef, chunks: Sequence[Chunk], options: Any, *, ctx: Any) -> Any:
            stop.event.set()
            yield from super().recognize(audio, chunks, options, ctx=ctx)

    journal = Journal()
    with pytest.raises(StageStopped):
        _runner(journal, stop).run([_recognition(Stops())], _state())
    assert journal.writes[-2][0][0].status == "running"
    assert journal.last[0].status == "pending" and journal.writes[-1][1] is None


def test_a_failed_reset_is_only_logged(caplog: pytest.LogCaptureFixture) -> None:
    class Refuses(Journal):
        def record(self, records: Sequence[StageRecord], current: str | None, progress: float, event: Any) -> None:
            if any(r.status == "pending" for r in records) and self.writes:
                raise RuntimeError("database down")
            super().record(records, current, progress, event)

    caplog.set_level(logging.INFO)
    stop = Stop()
    stage = PlannedStage(StageName.RECOGNITION, routes=(Route(Recognizer(fail_always=StageStopped("stop")), "m"),))
    with pytest.raises(StageStopped):
        _runner(Refuses(), stop).run([stage], _state())
    assert "not reset" in caplog.text


def test_a_lost_claim_noticed_by_a_progress_write_passes_through_unwrapped() -> None:
    from specivo_speech.workers.steps import LostClaim

    class Lost(Journal):
        def progress(self, progress: float) -> None:
            raise LostClaim("job-1")

    journal = Lost()
    recognizer = Recognizer()
    with pytest.raises(LostClaim):
        _runner(journal).run([_recognition(recognizer)], _state())
    assert recognizer.closed == 1 and "stage_finished" not in journal.kinds()


def test_retry_policy_needs_one_try() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        RetryPolicy(tries=0)


def test_a_stored_stage_record_that_does_not_read_is_left_out_of_the_response(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from specivo_speech.api.v1 import render

    stored: Any = [{"stage": "recognition", "status": "ok", "key": "k"}, {"status": "ok"}, "not a record"]
    assert [s.stage for s in render._stages(stored)] == ["recognition"]
    assert caplog.text.count("left out") == 2

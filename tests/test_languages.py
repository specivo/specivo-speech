"""Languages: detection as a stage of its own, candidate lists, routing per chunk to each
language's recogniser, a language on every segment, per-language word timings and their
warnings, the coverage table, and the per-language text rules.

A recording in English and Thai is the running example: English first, then Thai. The
deployment has an English aligner and no Thai one, so the Thai segments get no word
timings: a warning when word timings are ``preferred``, a failure when ``required``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile

from specivo_speech.engines.pool import Budget, ModelPool, PooledAligner, decode_mb, need_mb
from specivo_speech.engines.whisper import WhisperRecognizer
from specivo_speech.pipeline import assemble as assemble_module
from specivo_speech.pipeline import languages, planner
from specivo_speech.pipeline.assemble import assemble
from specivo_speech.pipeline.languages import DetectionPolicy
from specivo_speech.pipeline.runner import Runner
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.registry import catalogue, coverage
from specivo_speech.stages.errors import PermanentStageError, StageFailed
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
    StageName,
    VadOptions,
    Word,
)
from specivo_speech.transcript import build
from specivo_speech.workers import inference
from tests.adapter_kit import KitContext, run_identifier
from tests.test_stage_runner import Journal, Stop
from tests.transcript_checks import assert_valid

TEXT = {"en": "Good morning.", "th": "สวัสดีตอนเช้า"}
# Speech in four stretches; English in the first half of the recording, Thai after.
REGIONS = (Region(0, 6_000), Region(7_000, 13_000), Region(14_000, 20_000), Region(21_000, 27_000))
DURATION_MS = 28_000
# An English recogniser that detects the language, a Thai one, voice activity and an
# English aligner: Thai has no aligner here.
INSTALLED = ("whisper-small", "whisper-th-large-v3-combined", "silero-vad-v6", "wav2vec2-base-960h-en")


# -- fakes: adapters the model pool makes, one per catalogue entry ---------------------


class Loaded:
    """Records loads and unloads in ``events``."""

    events: list[str]
    model_id: str = ""

    def load(self, entry: Any, device: str = "cpu", compute_type: str = "") -> None:
        self.model_id = entry.id
        self.events.append(f"load {entry.id}")

    def unload(self) -> None:
        self.events.append(f"unload {self.model_id}")


class Vad(Loaded):
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake-vad", library="fake")

    def detect(self, audio: AudioRef, options: VadOptions, *, ctx: Any) -> list[Region]:
        """``REGIONS``, scaled to the audio."""
        scale = audio.duration_ms / DURATION_MS
        return [Region(round(r.start_ms * scale), round(r.end_ms * scale)) for r in REGIONS]


def _language_at(chunk: Chunk, duration_ms: int = DURATION_MS) -> str:
    return "en" if chunk.start_ms * 2 < duration_ms else "th"


class Whisper(Loaded):
    """A recogniser that also identifies the language (by time: English, then Thai) and
    writes each chunk's text in the chunk's language."""

    def __init__(self, events: list[str], seen: dict[str, list[int]]) -> None:
        self.events, self.seen = events, seen

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake-whisper", library="fake")

    def capabilities(self) -> RecognizerCapabilities:
        return RecognizerCapabilities(max_chunk_ms=30_000, detects_language=True)

    def identify(self, audio: AudioRef, chunks: Sequence[Chunk], candidates: Any, *, ctx: Any) -> list[LanguageSpan]:
        assert f"load {self.model_id}" in self.events, "the detector is loaded"
        spans = []
        for chunk in chunks:
            ctx.check()
            found = _language_at(chunk, audio.duration_ms)
            other = "th" if found == "en" else "en"
            assert not candidates or found in candidates
            scores = (LanguageScore(found, 0.95), LanguageScore(other, 0.05))
            spans.append(LanguageSpan(chunk.index, chunk.start_ms, chunk.end_ms, found, 0.95, scores))
        return spans

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: Any
    ) -> Iterator[RecognizedChunk]:
        assert self.events[-1] == f"load {self.model_id}" or f"load {self.model_id}" in self.events
        ctx.check()
        self.seen.setdefault(self.model_id, []).extend(c.index for c in chunks)
        for chunk in chunks:
            language = chunk.language or "en"
            text = TEXT[language]
            segment = RecSegment(chunk.index, chunk.start_ms, chunk.start_ms + 1_500, text, language=language)
            yield RecognizedChunk(chunk.index, language, (segment,))


class Aligner(Loaded):
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake-aligner", library="fake")

    def align(self, audio: AudioRef, segments: Sequence[RecSegment], language: str, *, ctx: Any) -> list[RecSegment]:
        assert language == "en", "only the English aligner is installed"
        out = []
        for s in segments:
            words = (Word("Good", s.start_ms, s.start_ms + 500, 0.9), Word("morning.", s.start_ms + 600, s.end_ms, 0.8))
            out.append(replace(s, words=words, word_source="aligned"))
        return out


def _pool(
    events: list[str], seen: dict[str, list[int]], budget_mb: int | None = None, whisper_batch_size: int = 16
) -> ModelPool:
    return ModelPool(
        whisper_batch_size=whisper_batch_size,
        device="cpu",
        compute_type="int8",
        catalogue=catalogue.cached(),
        models_dir=Path("/nonexistent"),
        budget=Budget(budget_mb),
        adapters={
            "silero-vad": lambda: Vad(events),
            "faster-whisper": lambda: Whisper(events, seen),
            "wav2vec2-align": lambda: Aligner(events),
        },
    )


@pytest.fixture
def audio(tmp_path: Path) -> AudioRef:
    path = tmp_path / "two-languages.flac"
    soundfile.write(str(path), np.zeros(16 * DURATION_MS, dtype="float32"), 16000, format="FLAC", subtype="PCM_16")
    return AudioRef(path=path, duration_ms=DURATION_MS)


def _plan(installed: Sequence[str] = INSTALLED, **kw: Any) -> planner.Plan:
    available = planner.Available.of(catalogue.cached().require(i) for i in installed)
    kw.setdefault("language", "auto")
    kw.setdefault("diarization", "off")
    kw.setdefault("tier", "accurate")
    return planner.plan(planner.Request(**kw), available)


def _run(job_plan: planner.Plan, pool: Any, audio: AudioRef, tmp_path: Path, policy: DetectionPolicy | None = None):
    stages = inference.stages(job_plan, pool, audio, VadOptions(), policy)
    runner = Runner(job_id="j", journal=Journal(), stop=Stop(), scratch_dir=tmp_path)
    return runner.run(stages, PipelineState(audio=audio, chunks=()))


def _document(job_plan: planner.Plan, result: Any) -> dict[str, Any]:
    """The transcript as the worker builds it (``transcribe_job._recognise``)."""
    segments = assemble(result.state, punctuated=True)
    detection = result.state.detection
    alignment = result.record(StageName.ALIGNMENT)
    warnings = [
        *(detection.warnings if detection else ()),
        *result.warnings,
        *inference.uncovered_alignment(job_plan, alignment is not None and alignment.status == "ok", segments),
    ]
    run = build.Run(
        transcript_id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
        request={},
        word_timings="preferred",
        duration_ms=DURATION_MS,
    )
    fields = {"detected": [{"code": c, "share": s} for c, s in detection.shares]} if detection else {}
    output = build.Output(
        segments,
        result.state.chunks,
        result.state.recognized or (),
        result.records,
        warnings,
        stage_fields={"language_id": {"candidates": list(job_plan.candidates), **fields}},
    )
    document = build.build(run, output)
    assert_valid(document)
    return document


# -- the done condition: English and Thai in one recording ------------------------------


def test_a_two_language_recording_gets_a_language_per_segment_and_a_warning_for_thai(
    audio: AudioRef, tmp_path: Path
) -> None:
    events: list[str] = []
    seen: dict[str, list[int]] = {}
    job_plan = _plan(candidates=("en", "th"), code_switching="segments")
    assert job_plan.recognition.models == {"th": "whisper-th-large-v3-combined"}
    assert job_plan.alignment.models == {"en": "wav2vec2-base-960h-en"}, "Thai has no aligner here"
    result = _run(job_plan, _pool(events, seen), audio, tmp_path)

    assert [c.language for c in result.state.chunks] == ["en", "en", "th", "th"]
    assert seen == {"whisper-small": [0, 1], "whisper-th-large-v3-combined": [2, 3]}, "each chunk to its language"
    statuses = {r.stage: (r.status, r.reason) for r in result.records}
    assert statuses["language_id"] == ("ok", None) and statuses["alignment"] == ("ok", None)

    document = _document(job_plan, result)
    assert [(s["language"], s["text"], s["word_timings"]) for s in document["segments"]] == [
        ("en", "Good morning.", "aligned"),
        ("en", "Good morning.", "aligned"),
        ("th", TEXT["th"], "unavailable"),
        ("th", TEXT["th"], "unavailable"),
    ]
    assert [s["words"] is None for s in document["segments"]] == [False, False, True, True]
    assert [(lang["code"], lang["share"]) for lang in document["languages"]] == [("en", 0.5), ("th", 0.5)]
    stages = {s["stage"]: s for s in document["stages"]}
    assert (stages["alignment"]["status"], stages["alignment"]["reason"]) == ("partial", "no_model")
    assert stages["alignment"]["skipped_languages"] == ["th"]
    assert stages["language_id"]["model"] == "whisper-small"
    assert stages["language_id"]["candidates"] == ["en", "th"]
    assert stages["language_id"]["detected"] == [{"code": "en", "share": 0.5}, {"code": "th", "share": 0.5}]
    (warning,) = document["warnings"]
    assert (warning["code"], warning["stage"], warning["language"], warning["segments"]) == (
        "word_timings_unavailable",
        "alignment",
        "th",
        2,
    )


def test_required_word_timings_and_a_language_without_an_aligner_fail(audio: AudioRef, tmp_path: Path) -> None:
    with pytest.raises(planner.PlanRefused) as refused:
        _plan(candidates=("en", "th"), code_switching="segments", word_timings="required")
    assert (refused.value.code, refused.value.details["uncovered"]) == ("alignment_unavailable", ["th"])
    with pytest.raises(planner.PlanRefused) as known:
        _plan(language="th", word_timings="required")
    assert known.value.code == "alignment_unavailable"
    # A plan that still reaches the worker this way (another worker's aligner, say):
    # the Thai segments fail the required alignment with the same code.
    preferred = _plan(candidates=("en", "th"), code_switching="segments")
    required = replace(preferred, alignment=replace(preferred.alignment, mode="required"))
    with pytest.raises(StageFailed) as failed:
        _run(required, _pool([], {}), audio, tmp_path)
    assert failed.value.stage == "alignment"
    assert isinstance(failed.value.__cause__, PermanentStageError)
    assert failed.value.__cause__.code == "alignment_unavailable"


def test_whole_file_detection_routes_every_chunk_to_the_winner(audio: AudioRef, tmp_path: Path) -> None:
    seen: dict[str, list[int]] = {}
    job_plan = _plan()
    assert (job_plan.language, job_plan.language_id.model) == ("auto", "whisper-small")
    result = _run(job_plan, _pool([], seen), audio, tmp_path)
    detection = result.state.detection
    assert detection is not None and detection.language == "en"
    assert {c.language for c in result.state.chunks} == {"en"}
    # The plan may route Thai to the Thai model, whose window (20 s) is the shortest: the
    # 27 s of speech are two chunks, both recognised by the winner's recogniser.
    assert seen == {"whisper-small": [0, 1]}, "two chunks and one recogniser"


def test_whole_file_detection_of_a_mixed_recording_warns() -> None:
    chunks = (Chunk(0, 0, 13_000), Chunk(1, 14_000, 27_000))
    spans = [
        LanguageSpan(c.index, c.start_ms, c.end_ms, _language_at(c), 0.9, (LanguageScore(_language_at(c), 0.9),))
        for c in languages.samples(chunks)
    ]
    detection = languages.whole_file(chunks, spans, DetectionPolicy())
    assert [w["code"] for w in detection.warnings] == ["language_uncertain", "mixed_language_suspected"]
    assert detection.warnings[1]["languages"] == ["en", "th"]


# -- the model pool: recognisers take turns --------------------------------------------


def test_through_a_pool_that_fits_one_recogniser_they_take_turns(audio: AudioRef, tmp_path: Path) -> None:
    events: list[str] = []
    cat = catalogue.cached()
    thai = cat.require("whisper-th-large-v3-combined")
    # The Thai recogniser, the vad and its decode room (a batch of one chunk), and no room for
    # the English recogniser beside them.
    budget = need_mb(thai, "cpu") + need_mb(cat.require("silero-vad-v6"), "cpu") + decode_mb(thai, "cpu", 1) + 500
    pool = _pool(events, {}, budget_mb=budget, whisper_batch_size=1)
    result = _run(_plan(candidates=("en", "th"), code_switching="segments"), pool, audio, tmp_path)
    assert [c.language for c in result.state.chunks] == ["en", "en", "th", "th"]
    loads = [e for e in events if "whisper" in e]
    assert loads[:3] == [
        "load whisper-small",
        "unload whisper-small",
        "load whisper-th-large-v3-combined",
    ], "the English recogniser (also the detector) first, then the Thai one in its place"
    assert pool.used_mb() <= budget
    assert set(pool._job) >= {"whisper-small", "whisper-th-large-v3-combined"}


# -- the planner -----------------------------------------------------------------------


def test_auto_routes_each_language_it_may_detect_to_its_own_recogniser() -> None:
    from tests.helpers import TEST_MODELS

    job_plan = _plan(installed=TEST_MODELS, tier="balanced")
    assert (job_plan.recognizer, job_plan.language_id.model) == ("whisper-large-v3", "whisper-large-v3")
    assert job_plan.recognition.models == {"ru": "gigaam-v4-ctc", "th": "whisper-th-large-v3-combined"}
    assert job_plan.recognizer_for("ru") == "gigaam-v4-ctc" and job_plan.recognizer_for("de") == "whisper-large-v3"
    assert "ru" not in (job_plan.alignment.models or {}), "GigaAM times its words itself"
    assert set(job_plan.recognizers()) == {"whisper-large-v3", "gigaam-v4-ctc", "whisper-th-large-v3-combined"}
    assert {"gigaam-v4-ctc", "whisper-th-large-v3-combined"} <= set(job_plan.models())


def test_candidates_settle_the_language_or_are_refused() -> None:
    one = _plan(candidates=("th-TH",))
    assert (one.language, one.language_id.status, one.candidates) == ("th", "not_needed", ())
    two = _plan(candidates=("en-GB", "th"))
    assert (two.language, two.candidates) == ("auto", ("en", "th")), "compared by the primary subtag"
    with pytest.raises(planner.PlanRefused) as nobody:
        _plan(candidates=("en", "ja"), installed=("whisper-th-large-v3-combined", "gigaam-v4-ctc", "silero-vad-v6"))
    assert nobody.value.code == "unsupported_language"
    with pytest.raises(planner.PlanRefused) as no_detector:
        _plan(candidates=("ru", "th"), installed=("whisper-th-large-v3-combined", "gigaam-v4-ctc", "silero-vad-v6"))
    assert (no_detector.value.code, no_detector.value.details["candidates"]) == (
        "language_detection_unavailable",
        ["ru", "th"],
    )


def test_a_pinned_recogniser_detects_and_runs_every_language() -> None:
    job_plan = _plan(pins={"recognition": "whisper-small"}, candidates=("en", "th"))
    assert (job_plan.recognition.rule, job_plan.recognition.models) == ("pin", None)
    assert job_plan.language_id.model == "whisper-small"
    with pytest.raises(planner.PlanRefused) as refused:
        _plan(pins={"recognition": "whisper-th-large-v3-combined"}, candidates=("en", "th"))
    assert (refused.value.code, refused.value.details["model"]) == (
        "unsupported_language",
        "whisper-th-large-v3-combined",
    )


def test_the_plan_keeps_its_languages_through_json() -> None:
    job_plan = _plan(candidates=("en", "th"), code_switching="segments")
    data = job_plan.to_json()
    assert (data["candidates"], data["code_switching"]) == (["en", "th"], "segments")
    assert data["stages"]["language_id"] == {"status": "planned", "model": "whisper-small", "rule": "recognizer"}
    assert planner.Plan.from_json(data) == job_plan
    fixed = _plan(language="en").to_json()
    assert "candidates" not in fixed and fixed["stages"]["language_id"] == {"status": "not_needed"}


# -- the decision ------------------------------------------------------------------------


def _chunks(*spans: tuple[int, int]) -> tuple[Chunk, ...]:
    return tuple(Chunk(i, a, b) for i, (a, b) in enumerate(spans))


def _span(chunk: Chunk, language: str, confidence: float = 0.9) -> LanguageSpan:
    return LanguageSpan(chunk.index, chunk.start_ms, chunk.end_ms, language, confidence)


def test_samples_are_the_longest_chunk_of_each_third_of_the_speech() -> None:
    chunks = _chunks((0, 1_000), (2_000, 9_000), (10_000, 12_000), (13_000, 20_000), (21_000, 22_000), (23_000, 29_000))
    assert [c.index for c in languages.samples(chunks)] == [1, 3, 5]
    assert languages.samples(chunks[:2]) == chunks[:2]


def test_whole_file_shares_and_a_sure_winner() -> None:
    chunks = _chunks((0, 10_000), (11_000, 20_000), (21_000, 30_000))
    spans = [_span(c, "th", 0.9) for c in chunks]
    detection = languages.whole_file(chunks, spans, DetectionPolicy())
    assert (detection.language, detection.shares, detection.warnings) == ("th", (("th", 1.0),), ())
    assert dict(detection.chunk_languages) == {0: "th", 1: "th", 2: "th"}
    assert languages.whole_file(chunks, [], DetectionPolicy()).language is None


def test_per_chunk_smoothing_absorbs_short_and_unsure_chunks() -> None:
    chunks = _chunks((0, 8_000), (8_500, 9_500), (10_000, 18_000), (18_500, 26_000), (26_500, 36_000))
    spans = [
        _span(chunks[0], "en"),
        _span(chunks[1], "th"),  # 1 s: too short, takes its longer neighbour's
        _span(chunks[2], "en"),
        _span(chunks[3], "th", 0.4),  # unsure: takes its longer neighbour's (the Thai one)
        _span(chunks[4], "th"),
    ]
    detection = languages.per_chunk(chunks, spans, DetectionPolicy())
    assert [detection.chunk_languages[c.index] for c in chunks] == ["en", "en", "en", "th", "th"]


def test_a_single_chunk_between_two_runs_needs_length_and_confidence() -> None:
    chunks = _chunks((0, 8_000), (8_500, 12_500), (13_000, 21_000))
    weak = [_span(chunks[0], "en"), _span(chunks[1], "th", 0.95), _span(chunks[2], "en")]
    assert languages.per_chunk(chunks, weak, DetectionPolicy()).chunk_languages[1] == "en", "4 s is too short"
    longer = _chunks((0, 8_000), (8_500, 15_000), (15_500, 23_000))
    sure = [_span(longer[0], "en"), _span(longer[1], "th", 0.95), _span(longer[2], "en")]
    assert languages.per_chunk(longer, sure, DetectionPolicy()).chunk_languages[1] == "th"


def test_at_most_max_languages_the_smallest_are_merged_with_a_warning() -> None:
    chunks = _chunks((0, 9_000), (10_000, 19_000), (20_000, 24_000), (25_000, 34_000))
    spans = [_span(chunks[0], "en"), _span(chunks[1], "th"), _span(chunks[2], "de"), _span(chunks[3], "en")]
    detection = languages.per_chunk(chunks, spans, DetectionPolicy(max_languages=2))
    assert [detection.chunk_languages[c.index] for c in chunks] == ["en", "th", "th", "en"]
    (warning,) = detection.warnings
    assert (warning["code"], warning["languages"]) == ("languages_merged", ["de"])


# -- the Whisper adapter as a language identifier ---------------------------------------


class _Backend:
    def languages(self, pcm: Any) -> list[tuple[str, float]]:
        return [("de", 0.5), ("en", 0.3), ("th", 0.2)]

    def transcribe(self, pcms: Sequence[Any], language: str) -> list[str]:
        return ["" for _ in pcms]


def test_whisper_identifies_within_the_candidates(
    audio: AudioRef, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = WhisperRecognizer(backend=lambda model, device, compute: _Backend(), batch_size=4)
    adapter.load(catalogue.cached().require("whisper-small"))
    chunks = _chunks((0, 6_000), (7_000, 13_000))
    spans = run_identifier(adapter, audio, chunks, ("en", "th"), KitContext(scratch_dir=tmp_path), monkeypatch, caplog)
    assert [(s.language, s.confidence) for s in spans] == [("en", 0.6), ("en", 0.6)]
    assert spans[0].scores == (LanguageScore("en", 0.6), LanguageScore("th", 0.4))
    free = run_identifier(adapter, audio, chunks[:1], None, KitContext(scratch_dir=tmp_path), monkeypatch, caplog)
    assert free[0].language == "de"


# -- the pooled aligner ------------------------------------------------------------------


def test_the_pooled_aligner_passes_native_and_uncovered_segments(tmp_path: Path) -> None:
    pool = _pool([], {})
    native = RecSegment(0, 0, 1_000, "x", language="ru", words=(Word("x", 0, 1_000),), word_source="native")
    thai = RecSegment(1, 1_000, 2_000, TEXT["th"], language="th")
    ctx = KitContext(scratch_dir=tmp_path)
    audio = AudioRef(path=tmp_path / "none.flac", duration_ms=2_000)
    preferred = PooledAligner(pool, {"en": "wav2vec2-base-960h-en"}, skip_uncovered=True)
    assert preferred.align(audio, [native], "ru", ctx=ctx) == [native]
    assert preferred.align(audio, [thai], "th", ctx=ctx) == [thai]
    with pytest.raises(PermanentStageError) as raised:
        PooledAligner(pool, {"en": "wav2vec2-base-960h-en"}).align(audio, [thai], "th", ctx=ctx)
    assert raised.value.code == "alignment_unavailable"


# -- the coverage table -------------------------------------------------------------------


def test_the_coverage_table_of_the_installed_models() -> None:
    cat = catalogue.cached()
    rows = {r.code: r for r in coverage.table(cat.require(i) for i in INSTALLED)}
    assert set(rows) >= {"en", "th"}
    assert rows["th"].recognizers == ("whisper-th-large-v3-combined", "whisper-small")
    assert (rows["th"].aligners, rows["th"].word_unit, rows["th"].language_id) == ((), None, True)
    assert (rows["en"].aligners, rows["en"].word_unit) == (("wav2vec2-base-960h-en",), "word")
    gigaam = {r.code: r for r in coverage.table([cat.require("gigaam-v4-ctc")])}
    assert (gigaam["ru"].word_unit, gigaam["ru"].language_id) == ("word", False), "native word timings"


def test_the_coverage_page_is_current() -> None:
    assert coverage.main(["--check"]) == 0


# -- text rules per language ----------------------------------------------------------------


def test_text_loses_control_and_bidirectional_marks_but_keeps_joiners() -> None:
    assert build.clean("Good‮ morning⁦.⁩\x07") == "Good morning."
    assert build.clean("क्‍ष") == "क्‍ष", "a zero-width joiner stays"


def test_sentences_of_languages_without_spaces_are_joined_without_one() -> None:
    a = RecSegment(0, 0, 1_000, "おはよう", language="ja")
    b = RecSegment(1, 1_200, 2_000, "ございます。", language="ja")
    state = PipelineState(
        audio=AudioRef(path=Path("x"), duration_ms=2_000),
        chunks=(Chunk(0, 0, 1_000), Chunk(1, 1_000, 2_000)),
        segments=(a, b),
    )
    (joined,) = assemble(state, punctuated=True)
    assert joined.text == "おはようございます。"
    thai = (replace(a, text="สวัสดี", language="th"), replace(b, text="ตอนเช้า.", language="th"))
    (spaced,) = assemble(replace(state, segments=thai), punctuated=True)
    assert spaced.text == "สวัสดี ตอนเช้า.", "Thai puts a space between phrases"
    assert "th" not in assemble_module.NO_SPACE_LANGUAGES


# -- the API and the worker -----------------------------------------------------------------


class TestSubmit:
    async def test_candidates_and_code_switching_are_kept_in_the_request_and_plan(self, client: Any) -> None:
        from tests.v1 import create_job

        job = await create_job(client, language_candidates=["en", "th"], code_switching="segments")
        settings = job["request"]["transcription"]
        assert (settings["language"], settings["language_candidates"], settings["code_switching"]) == (
            "auto",
            ["en", "th"],
            "segments",
        )
        assert settings["models"]["recognition_by_language"]["th"] == "whisper-th-large-v3-combined"
        assert job["plan"]["stages"]["language_id"]["status"] == "planned"
        assert (job["plan"]["candidates"], job["plan"]["code_switching"]) == (["en", "th"], "segments")

    async def test_one_candidate_runs_that_language(self, client: Any) -> None:
        from tests.v1 import create_job

        job = await create_job(client, language_candidates=["th"])
        assert job["request"]["transcription"]["language"] == "th"
        assert job["plan"]["stages"]["language_id"] == {"status": "not_needed"}

    @pytest.mark.parametrize(
        ("options", "code"),
        [
            ({"language": "en", "language_candidates": ["en", "th"]}, "invalid_params"),
            ({"language": "th", "code_switching": "segments"}, "invalid_params"),
            ({"language_candidates": ["en", "zu"]}, "unsupported_language"),
        ],
    )
    async def test_what_cannot_run_is_422(self, client: Any, options: dict, code: str) -> None:
        from tests.v1 import error, transcribe, upload

        file = await upload(client)
        assert error(await transcribe(client, file["id"], **options), 422)["code"] == code

    async def test_invalid_candidate_lists(self, client: Any) -> None:
        from tests.v1 import field_codes, transcribe, upload

        file = await upload(client)
        too_many = ["en", "th", "de", "fr", "it", "es"]
        resp = await transcribe(client, file["id"], language_candidates=too_many, code_switching="x")
        assert sorted(field_codes(resp)) == [
            ("body", "code_switching", "invalid_value"),
            ("body", "language_candidates", "too_long"),
        ]

    async def test_no_detector_is_422(self, client: Any) -> None:
        from sqlalchemy import delete

        from specivo_speech.store import guard
        from specivo_speech.store.engine import begin
        from specivo_speech.store.tables import workers as workers_table
        from tests import helpers
        from tests.v1 import error, transcribe, upload

        with guard.unguarded(), begin() as conn:
            conn.execute(delete(workers_table))
        helpers.register_inference_worker(["gigaam-v4-ctc", "whisper-th-large-v3-combined", "silero-vad-v6"])
        file = await upload(client)
        plain = error(await transcribe(client, file["id"], language="auto"), 422)
        assert (plain["code"], plain["details"]["reason"]) == ("unsupported_language", "detection_unavailable")
        found = error(await transcribe(client, file["id"], code_switching="segments"), 422)
        assert (found["code"], found["details"]["supported"]) == ("language_detection_unavailable", ["ru", "th"])

    async def test_capabilities_show_the_word_unit_and_detection(self, client: Any) -> None:
        from tests.conftest import auth_headers

        caps = (await client.get("/v1/capabilities", headers=auth_headers())).json()
        rows = {row["code"]: row for row in caps["languages"]}
        assert (rows["en"]["word_unit"], rows["ru"]["word_unit"]) == ("word", "word")
        assert caps["features"]["language_detection"] is True


def test_a_two_language_job_runs_through_the_worker(
    north: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole worker path: the plan stored on the job, the stages, the stored
    transcript with a language per segment and the Thai warning on the job."""
    import threading

    from specivo_speech.blob.local import LocalBlobStore
    from specivo_speech.transcript import storage
    from tests import helpers, test_worker

    monkeypatch.setattr(inference, "SWITCHING_JOIN_MS", 300)  # the fake recording is 1.5 s long
    monkeypatch.setenv("LANGUAGE_MIN_RUN_MS", "0")
    blobs = LocalBlobStore(tmp_path / "blobs")
    request = test_worker._request(
        retention="keep",
        language="auto",
        language_candidates=["en", "th"],
        code_switching="segments",
        tier="accurate",
        models={},
    )
    planned_with = helpers.plan_of
    monkeypatch.setattr(helpers, "plan_of", lambda req: planned_with(req, INSTALLED))  # no Thai aligner
    job_id = test_worker._submit(north, blobs, request)
    seen: dict[str, list[int]] = {}
    worker = test_worker._worker(blobs, _pool([], seen))  # ty: ignore[invalid-argument-type]
    assert worker.round(threading.Event())
    job = test_worker._job(north, job_id)
    assert job.status == "succeeded", job.error
    assert seen == {"whisper-small": [0, 1], "whisper-th-large-v3-combined": [2, 3]}
    assert job.result["language"] in ("en", "th")
    (transcript,) = test_worker._table(test_worker.transcripts)
    document = storage.decode(blobs.read_bytes(transcript["blob_key"]))
    assert_valid(document)
    languages_of = [s["language"] for s in document["segments"]]
    assert languages_of[0] == "en" and languages_of[-1] == "th" and set(languages_of) == {"en", "th"}
    thai = [s for s in document["segments"] if s["language"] == "th"]
    assert {s["word_timings"] for s in thai} == {"unavailable"}
    # the short Thai parts (no sentence end, close together) are joined into one segment
    assert [(w["code"], w["language"], w["segments"]) for w in job.warnings] == [
        ("word_timings_unavailable", "th", len(thai))
    ]
    assert document["warnings"] == job.warnings
    assert sorted(transcript["languages"]) == ["en", "th"]


def test_two_weak_chunks_side_by_side_keep_their_own_languages() -> None:
    short = _chunks((0, 2_000), (2_500, 4_800))
    detection = languages.per_chunk(short, [_span(short[0], "en"), _span(short[1], "th")], DetectionPolicy())
    assert dict(detection.chunk_languages) == {0: "en", 1: "th"}, "no strong neighbour: never swapped"
    unsure = _chunks((0, 8_000), (8_500, 16_000))
    spans = [_span(unsure[0], "en", 0.2), _span(unsure[1], "th", 0.2)]
    assert dict(languages.per_chunk(unsure, spans, DetectionPolicy()).chunk_languages) == {0: "en", 1: "th"}


def test_a_second_recogniser_that_fails_to_load_ends_the_attempt_not_the_stage(audio: AudioRef, tmp_path: Path) -> None:
    from specivo_speech.core.models_dir import ModelNotInstalled

    events: list[str] = []
    pool = _pool(events, {})
    real_load = pool.load

    def load(kind: Any, model_id: str | None = None) -> None:
        if model_id == "whisper-th-large-v3-combined":
            raise ModelNotInstalled("Model whisper-th-large-v3-combined is not installed.")
        real_load(kind, model_id)

    pool.load = load
    with pytest.raises(ModelNotInstalled):
        _run(_plan(candidates=("en", "th"), code_switching="segments"), pool, audio, tmp_path)


class _Deaf(Whisper):
    def identify(self, audio: AudioRef, chunks: Sequence[Chunk], candidates: Any, *, ctx: Any) -> list[LanguageSpan]:
        raise RuntimeError("the model scored no language")


def test_failed_detection_goes_on_with_the_main_recogniser(audio: AudioRef, tmp_path: Path) -> None:
    seen: dict[str, list[int]] = {}
    pool = _pool([], seen)
    pool.adapters = {**pool.adapters, "faster-whisper": lambda: _Deaf([], seen)}
    result = _run(_plan(candidates=("en", "th"), code_switching="segments"), pool, audio, tmp_path)
    assert [w["code"] for w in result.warnings] == ["language_id_failed"]
    assert result.state.detection is None
    assert seen == {"whisper-small": [0, 1, 2, 3]}, "every chunk to the main recogniser"

"""Every stage adapter of ``engines`` through the adapter test kit, with fake models (and
the real Silero VAD, a small model that ships inside the faster-whisper wheel)."""

from __future__ import annotations

import logging
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile

from specivo_speech.engines import align, diarize, gigaam_asr, silero, whisper
from specivo_speech.engines.align import TimedWord
from specivo_speech.registry import catalogue
from specivo_speech.stages.errors import PermanentStageError, ResourceExhausted, StageStopped
from specivo_speech.stages.types import (
    AudioRef,
    Chunk,
    DiarizeOptions,
    RecognizeOptions,
    RecSegment,
    VadOptions,
    Word,
)
from tests.adapter_kit import (
    KitContext,
    check_recognizer_stops,
    run_aligner,
    run_diarizer,
    run_recognizer,
    run_vad,
)

SR = 16000


def _audio(tmp_path: Path, seconds: float = 12.0, voiced: Sequence[tuple[float, float]] = ()) -> AudioRef:
    """A FLAC file of recognition audio: silence with vowel-like sound in ``voiced``."""
    pcm = np.zeros(int(seconds * SR), dtype="float32")
    t = np.arange(len(pcm)) / SR
    for start, end in voiced:
        part = slice(int(start * SR), int(end * SR))
        f0 = 140 + 20 * np.sin(2 * np.pi * 0.7 * t[part])
        tone = sum(np.sin(2 * np.pi * k * f0 * t[part]) / k for k in range(1, 12))
        syllables = 0.5 * (1 + np.sin(2 * np.pi * 4 * t[part]))
        pcm[part] = 0.1 * tone * syllables
    path = tmp_path / "audio.flac"
    soundfile.write(str(path), pcm, SR, format="FLAC", subtype="PCM_16")
    return AudioRef(path=path, duration_ms=round(len(pcm) * 1000 / SR))


CHUNKS = (
    Chunk(0, 500, 4_000, language="en"),
    Chunk(1, 5_000, 6_000, language="en"),
    Chunk(2, 7_000, 11_500, language="en"),
)


def _timed(segment: RecSegment) -> tuple[Word, ...]:
    assert segment.words is not None
    return segment.words


@pytest.fixture
def ctx(tmp_path: Path) -> KitContext:
    return KitContext(scratch_dir=tmp_path)


def test_adapter_modules_import_no_ml_library() -> None:
    """An adapter imports its library in ``load``, never at module import."""
    code = (
        "import sys\n"
        "import specivo_speech.engines.pool, specivo_speech.engines.silero, specivo_speech.engines.whisper\n"
        "import specivo_speech.engines.gigaam_asr, specivo_speech.engines.align, specivo_speech.engines.diarize\n"
        "import specivo_speech.workers.inference\n"
        "heavy = {'torch', 'whisperx', 'faster_whisper', 'gigaam', 'pyannote', 'onnxruntime', 'ctranslate2'}\n"
        "print(sorted(heavy & set(sys.modules)))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120)
    assert out.stdout.strip() == "[]"


# -- silero-vad (the real model) -------------------------------------------------


def test_silero_finds_no_speech_in_silence(tmp_path: Path, ctx: KitContext, monkeypatch) -> None:
    adapter = silero.SileroVad()
    adapter.load()
    assert run_vad(adapter, _audio(tmp_path, 5.0), ctx, monkeypatch) == []
    assert ctx.checks == 1 and ctx.reports == [1.0]


def test_silero_regions_keep_their_bounds_on_sound(tmp_path: Path, ctx: KitContext, monkeypatch) -> None:
    adapter = silero.SileroVad()
    adapter.load()
    audio = _audio(tmp_path, 8.0, voiced=[(1.0, 3.0), (5.0, 7.0)])
    run_vad(adapter, audio, ctx, monkeypatch, VadOptions(threshold=0.3))  # the kit checks the bounds


def test_silero_scores_in_blocks_and_joins_speech_across_a_block_edge(
    tmp_path: Path, ctx: KitContext, monkeypatch
) -> None:
    monkeypatch.setattr(silero, "BLOCK_SECS", 4)
    calls: list[int] = []

    def find(pcm: Any, options: VadOptions) -> list[tuple[int, int]]:
        calls.append(len(pcm))
        n = len(calls)
        if n == 1:
            return [(SR * 1, SR * 4)]  # speech up to the end of the block
        if n == 2:
            return [(0, SR * 1), (SR * 2, SR * 3)]
        return []

    adapter = silero.SileroVad(backend=lambda: find)
    adapter.load()
    regions = run_vad(adapter, _audio(tmp_path, 10.0), ctx, monkeypatch)
    assert calls == [4 * SR, 4 * SR, 2 * SR]
    assert [(r.start_ms, r.end_ms) for r in regions] == [(1000, 5000), (6000, 7000)]
    assert ctx.checks == 3


# -- faster-whisper (fake model) -------------------------------------------------


@dataclass
class FakeWhisper:
    found: list[tuple[str, float]] = field(default_factory=lambda: [("th", 0.6), ("en", 0.3)])
    detections: int = 0
    calls: list[tuple[list[int], str]] = field(default_factory=list)
    fail: Exception | None = None

    def languages(self, pcm: Any) -> list[tuple[str, float]]:
        assert len(pcm) <= 30 * SR
        self.detections += 1
        return self.found

    def transcribe(self, pcms: Sequence[Any], language: str) -> list[str]:
        if self.fail is not None:
            raise self.fail
        self.calls.append(([len(p) for p in pcms], language))
        return [f" Spoken  words number {len(p) // SR}. " if len(p) > SR else "  " for p in pcms]


def _whisper(fake: FakeWhisper, model_id: str = "whisper-small", batch_size: int = 2) -> whisper.WhisperRecognizer:
    adapter = whisper.WhisperRecognizer(backend=lambda spec, device, compute: fake, batch_size=batch_size)
    adapter.load(catalogue.cached().require(model_id), "cpu", "int8")
    return adapter


def test_whisper_decodes_in_the_requested_language(tmp_path: Path, ctx: KitContext, monkeypatch, caplog) -> None:
    fake = FakeWhisper()
    items = run_recognizer(_whisper(fake), _audio(tmp_path), CHUNKS, ctx, monkeypatch, caplog)
    assert fake.detections == 0, "a requested language is never detected"
    assert {language for _, language in fake.calls} == {"en"}
    assert [len(batch) for batch, _ in fake.calls] == [2, 1]
    assert fake.calls[0][0] == [16000, 56000], "batches sorted by length, shortest first"
    by_index = {i.chunk_index: i for i in items}
    assert by_index[0].segments[0].text == "Spoken words number 3."
    assert (by_index[0].segments[0].start_ms, by_index[0].segments[0].end_ms) == (500, 4000)
    assert by_index[1].segments == (), "a chunk without text yields no segment"
    assert all(s.words is None for i in items for s in i.segments), "Whisper gives no word times"
    assert ctx.checks == 2


def test_whisper_detects_once_when_no_language_is_given(tmp_path: Path, ctx: KitContext, monkeypatch, caplog) -> None:
    fake = FakeWhisper()
    chunks = [Chunk(c.index, c.start_ms, c.end_ms) for c in CHUNKS]
    items = run_recognizer(_whisper(fake), _audio(tmp_path), chunks, ctx, monkeypatch, caplog)
    assert fake.detections == 1
    assert {i.language for i in items} == {"th"}


def test_whisper_detection_keeps_to_the_candidates(tmp_path: Path, ctx: KitContext, monkeypatch, caplog) -> None:
    fake = FakeWhisper()
    chunks = [Chunk(c.index, c.start_ms, c.end_ms) for c in CHUNKS]
    options = RecognizeOptions(candidates=("en", "de"))
    items = run_recognizer(_whisper(fake), _audio(tmp_path), chunks, ctx, monkeypatch, caplog, options)
    assert {i.language for i in items} == {"en"}


def test_whisper_subset_stops_and_out_of_memory(tmp_path: Path, ctx: KitContext, monkeypatch, caplog) -> None:
    audio = _audio(tmp_path)
    adapter = _whisper(FakeWhisper())
    items = run_recognizer(adapter, audio, CHUNKS[2:], ctx, monkeypatch, caplog)
    assert [i.chunk_index for i in items] == [2]
    check_recognizer_stops(adapter, audio, CHUNKS, tmp_path)
    failing = _whisper(FakeWhisper(fail=RuntimeError("CUDA failed: out of memory")))
    with pytest.raises(ResourceExhausted):
        list(failing.recognize(audio, CHUNKS, RecognizeOptions(), ctx=ctx))


@pytest.mark.parametrize(("requested", "expected"), [(None, [2, 1]), (8, [2, 1]), (1, [1, 1, 1])])
def test_whisper_never_decodes_more_than_its_own_batch(
    tmp_path: Path, ctx: KitContext, requested: int | None, expected: list[int]
) -> None:
    """The model pool reserved decode memory for the worker's batch (2 here): a larger
    request is capped at it, a smaller one (a retry after running out) is kept."""
    fake = FakeWhisper()
    list(_whisper(fake).recognize(_audio(tmp_path), CHUNKS, RecognizeOptions(batch_size=requested), ctx=ctx))
    assert [len(batch) for batch, _ in fake.calls] == expected


def test_whisper_out_of_memory_names_the_batch_in_use(tmp_path: Path, ctx: KitContext) -> None:
    failing = _whisper(FakeWhisper(fail=RuntimeError("CUDA failed: out of memory")))
    with pytest.raises(ResourceExhausted) as caught:
        list(failing.recognize(_audio(tmp_path), CHUNKS, RecognizeOptions(batch_size=16), ctx=ctx))
    assert caught.value.batch_size == 2


def test_whisper_out_of_memory_while_detecting_names_no_batch(tmp_path: Path, ctx: KitContext) -> None:
    """Detection is not batched: a smaller batch would not help, so the error names none."""
    fake = FakeWhisper()

    def overflow(pcm: Any) -> list[tuple[str, float]]:
        raise RuntimeError("CUDA failed: out of memory")

    fake.languages = overflow
    chunks = [Chunk(c.index, c.start_ms, c.end_ms) for c in CHUNKS]
    with pytest.raises(ResourceExhausted) as caught:
        list(_whisper(fake).recognize(_audio(tmp_path), chunks, RecognizeOptions(), ctx=ctx))
    assert caught.value.batch_size is None


def test_whisper_keeps_the_detected_language_for_a_retry_of_the_rest(
    tmp_path: Path, ctx: KitContext, monkeypatch, caplog
) -> None:
    """A retry in place passes only the chunks still missing: they get the first call's language."""
    fake = FakeWhisper()
    adapter = _whisper(fake)
    audio = _audio(tmp_path)
    chunks = [Chunk(c.index, c.start_ms, c.end_ms) for c in CHUNKS]
    first = run_recognizer(adapter, audio, chunks[:1], ctx, monkeypatch, caplog)
    fake.found = [("en", 0.9)]
    rest = run_recognizer(adapter, audio, chunks[1:], ctx, monkeypatch, caplog)
    assert {i.language for i in first + rest} == {"th"} and fake.detections == 1
    (tmp_path / "other").mkdir()
    other = _audio(tmp_path / "other", seconds=6.0)
    assert {i.language for i in run_recognizer(adapter, other, chunks[:1], ctx, monkeypatch, caplog)} == {"en"}


def test_whisper_capabilities() -> None:
    caps = _whisper(FakeWhisper()).capabilities()
    assert caps.max_chunk_ms == 30_000 and caps.punctuates and not caps.native_word_timings
    assert caps.detects_language and caps.languages == ()
    thai = _whisper(FakeWhisper(), "whisper-th-large-v3-combined").capabilities()
    assert thai.languages == ("th",) and not thai.detects_language


# -- gigaam (fake model) ---------------------------------------------------------


@dataclass
class FakeGigaAM:
    batches: list[list[int]] = field(default_factory=list)

    def recognize(self, pcms: Sequence[Any], word_timestamps: bool) -> list[gigaam_asr.Heads]:
        assert word_timestamps
        self.batches.append([len(p) for p in pcms])
        out = []
        for p in pcms:
            secs = len(p) / SR
            e2e = [
                gigaam_asr._W("Good", 0.1, 0.4),
                gigaam_asr._W("evening.", 0.5, 0.9),
                gigaam_asr._W("Today", secs - 0.6, secs - 0.3),
            ]
            raw = [gigaam_asr._W("good", 0.1, 0.4), gigaam_asr._W("evening", 0.5, 0.9)]
            raw.append(gigaam_asr._W("today", secs - 0.6, secs - 0.3))
            out.append({"e2e": ("", e2e), "raw": ("", raw)})
        return out


def _gigaam(fake: FakeGigaAM) -> gigaam_asr.GigaAMRecognizer:
    adapter = gigaam_asr.GigaAMRecognizer(backend=lambda spec, device: fake, batch_size=2)
    adapter.load(catalogue.cached().require("gigaam-v4-ctc"), "cpu", "int8")
    return adapter


def test_gigaam_shifts_words_to_the_timeline_and_splits_sentences(
    tmp_path: Path, ctx: KitContext, monkeypatch, caplog
) -> None:
    fake = FakeGigaAM()
    chunks = [Chunk(c.index, c.start_ms, c.end_ms, language="ru") for c in CHUNKS]
    items = run_recognizer(_gigaam(fake), _audio(tmp_path), chunks, ctx, monkeypatch, caplog)
    assert fake.batches == [[16000, 56000], [72000]], "sorted by length"
    first = next(i for i in items if i.chunk_index == 0)
    assert [s.text for s in first.segments] == ["Good evening.", "Today"]
    assert [s.text_raw for s in first.segments] == ["good evening", "today"]
    assert _timed(first.segments[0])[0].start_ms == 600  # 0.1 s into the chunk at 500 ms
    assert first.segments[1].end_ms == 3700
    assert all(s.word_source == "native" and s.language == "ru" for s in first.segments)
    check_recognizer_stops(_gigaam(FakeGigaAM()), _audio(tmp_path), chunks, tmp_path)


def test_gigaam_out_of_memory_is_resource_exhausted(tmp_path: Path, ctx: KitContext) -> None:
    fake = FakeGigaAM()

    def overflow(pcms: Sequence[Any], word_timestamps: bool) -> list[gigaam_asr.Heads]:
        raise RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB")

    fake.recognize = overflow
    with pytest.raises(ResourceExhausted) as caught:
        list(_gigaam(fake).recognize(_audio(tmp_path), CHUNKS, RecognizeOptions(), ctx=ctx))
    assert caught.value.batch_size == 2, "the batch in use, which the retry halves"


@pytest.mark.parametrize(("requested", "expected"), [(16, [2, 1]), (1, [1, 1, 1])])
def test_gigaam_never_decodes_more_than_its_own_batch(
    tmp_path: Path, ctx: KitContext, requested: int, expected: list[int]
) -> None:
    fake = FakeGigaAM()
    chunks = [Chunk(c.index, c.start_ms, c.end_ms, language="ru") for c in CHUNKS]
    list(_gigaam(fake).recognize(_audio(tmp_path), chunks, RecognizeOptions(batch_size=requested), ctx=ctx))
    assert [len(b) for b in fake.batches] == expected


def test_gigaam_capabilities_and_the_realtime_call() -> None:
    adapter = _gigaam(FakeGigaAM())
    caps = adapter.capabilities()
    assert caps.native_word_timings and caps.max_chunk_ms == 25_000 and caps.languages == ("ru",)
    heads = adapter.recognize_heads(np.zeros(SR * 2, dtype="float32"), True)
    assert heads["e2e"][1][0].text == "Good"
    adapter.unload()
    with pytest.raises(RuntimeError, match="not loaded"):
        adapter.recognize_heads(np.zeros(SR, dtype="float32"))


def test_sentences_close_after_thirty_seconds() -> None:
    words = [gigaam_asr._W(f"w{i}", i * 2.0, i * 2.0 + 1.0) for i in range(20)]
    sentences = gigaam_asr.words_to_sentences(words, None)
    assert len(sentences) == 2 and sentences[0]["text_raw"] is None


# -- wav2vec2-align (fake model) ------------------------------------------------


@dataclass
class FakeAlignModel:
    language: str
    calls: int = 0

    def align(self, pcm: Any, text: str, start: float, end: float) -> list[TimedWord]:
        self.calls += 1
        assert len(pcm) <= (end - start + 2 * align.PAD_MS / 1000) * SR + 1, "only the segment's samples"
        if "explode" in text:
            raise RuntimeError("alignment failed")
        if "overflow" in text:
            raise RuntimeError("CUDA error: out of memory")
        tokens = text.split()
        step = (end - start) / len(tokens)
        return [
            (tok, None, None, None) if tok.isdigit() else (tok, start + i * step, start + (i + 1) * step, 0.9)
            for i, tok in enumerate(tokens)
        ]


@dataclass
class AlignLoader:
    loaded: list[str] = field(default_factory=list)

    def __call__(self, model: Any, language: str, device: str) -> FakeAlignModel:
        self.loaded.append(language)
        return FakeAlignModel(language)


EN_ALIGNER = catalogue.cached().require("wav2vec2-base-960h-en")
TH_ALIGNER = catalogue.cached().require("wav2vec2-large-xlsr-53-th")


def _aligner(loader: AlignLoader, entry: Any = EN_ALIGNER) -> align.Wav2Vec2Aligner:
    """The aligner of one catalogue entry, loaded."""
    adapter = align.Wav2Vec2Aligner(backend=loader)
    adapter.load(entry, "cpu", "int8")
    return adapter


def _segments(language: str = "en") -> list[RecSegment]:
    return [
        RecSegment(0, 500, 4000, "Good morning to you 42", language=language),
        RecSegment(2, 7000, 11500, "Plain words here", language=language),
    ]


def test_aligner_times_words_with_its_entry(tmp_path: Path, ctx: KitContext, monkeypatch, caplog) -> None:
    loader = AlignLoader()
    adapter = align.Wav2Vec2Aligner(backend=loader)
    with pytest.raises(RuntimeError, match="not loaded"):
        adapter.align(_audio(tmp_path), _segments(), "en", ctx=ctx)
    adapter.load(EN_ALIGNER, "cpu", "int8")
    adapter.load(EN_ALIGNER, "cpu", "int8")
    assert loader.loaded == ["en"] and adapter.language == "en", "loaded once"
    audio = _audio(tmp_path)
    out = run_aligner(adapter, audio, _segments(), "en", ctx, monkeypatch, caplog)
    assert [w.w for w in _timed(out[0])] == ["Good", "morning", "to", "you"], "an untimed word is left out"
    assert out[0].start_ms == 500 and out[0].end_ms == _timed(out[0])[-1].end_ms
    run_aligner(adapter, audio, _segments(), "en-US", ctx, monkeypatch, caplog)
    adapter.load(TH_ALIGNER, "cpu", "int8")
    assert loader.loaded == ["en", "th"] and adapter.language == "th", "another entry replaces the model"
    adapter.unload()
    assert adapter.language is None


def test_aligner_refuses_a_language_its_entry_does_not_cover(tmp_path: Path, ctx: KitContext) -> None:
    adapter = _aligner(AlignLoader())
    with pytest.raises(PermanentStageError) as raised:
        adapter.align(_audio(tmp_path), _segments("de"), "de", ctx=ctx)
    assert raised.value.code == "alignment_unavailable"


def test_aligner_keeps_going_past_a_failed_segment(tmp_path: Path, ctx: KitContext, monkeypatch, caplog) -> None:
    adapter = _aligner(AlignLoader())
    segments = [RecSegment(0, 500, 4000, "explode now"), *_segments()[1:]]
    out = run_aligner(adapter, _audio(tmp_path), segments, "en", ctx, monkeypatch, caplog)
    assert out[0].words == () and out[1].words
    with pytest.raises(RuntimeError):
        adapter.align(_audio(tmp_path), segments[:1], "en", ctx=ctx)


def test_aligner_stops_at_once_when_out_of_memory(tmp_path: Path, ctx: KitContext) -> None:
    loader = AlignLoader()
    adapter = _aligner(loader)
    segments = [RecSegment(0, 500, 4000, "overflow here"), *_segments()[1:]]
    with pytest.raises(ResourceExhausted):
        adapter.align(_audio(tmp_path), segments, "en", ctx=ctx)
    assert adapter._model is not None and adapter._model.calls == 1  # ty: ignore[missing-attribute]


# -- pyannote (fake pipeline) ------------------------------------------------------

PYANNOTE = catalogue.cached().require("pyannote-community-1")


def test_diarizer_names_speakers_by_first_speech(tmp_path: Path, ctx: KitContext, monkeypatch) -> None:
    seen: dict[str, Any] = {}

    def pipeline(pcm: Any, options: DiarizeOptions, progress: Any) -> list[diarize.RawTurn]:
        seen["options"] = options
        progress(0.5)
        return [(6.0, 9.0, "SPEAKER_00"), (0.4, 5.5, "SPEAKER_01"), (9.5, 30.0, "SPEAKER_00"), (3.0, 3.0, "X")]

    adapter = diarize.PyannoteDiarizer(backend=lambda model, device: pipeline)
    adapter.load(PYANNOTE, "cpu", "int8")
    turns = run_diarizer(adapter, _audio(tmp_path), ctx, monkeypatch, DiarizeOptions(max_speakers=3))
    assert [(t.start_ms, t.end_ms, t.speaker) for t in turns] == [
        (400, 5500, "S1"),
        (6000, 9000, "S2"),
        (9500, 12000, "S2"),
    ]
    assert seen["options"].max_speakers == 3 and ctx.reports == [0.5]


def test_no_adapter_logs_at_import_or_load(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    _whisper(FakeWhisper())
    _gigaam(FakeGigaAM())
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_diarizer_stops_inside_the_pipeline_and_maps_out_of_memory(tmp_path: Path) -> None:
    progressed: list[float] = []

    def pipeline(pcm: Any, options: DiarizeOptions, progress: Any) -> list[diarize.RawTurn]:
        for step in (0.25, 0.5, 0.75):
            progress(step)
            progressed.append(step)
        return []

    adapter = diarize.PyannoteDiarizer(backend=lambda model, device: pipeline)
    adapter.load(PYANNOTE, "cpu", "int8")
    stopping = KitContext(scratch_dir=tmp_path, stop_after=2)
    with pytest.raises(StageStopped):
        adapter.diarize(_audio(tmp_path), DiarizeOptions(), ctx=stopping)
    assert progressed == [0.25], "the stop was seen at the pipeline's next progress report"

    def overflow(pcm: Any, options: DiarizeOptions, progress: Any) -> list[diarize.RawTurn]:
        raise RuntimeError("MPS backend out of memory")

    adapter = diarize.PyannoteDiarizer(backend=lambda model, device: overflow)
    adapter.load(PYANNOTE, "cpu", "int8")
    with pytest.raises(ResourceExhausted):
        adapter.diarize(_audio(tmp_path), DiarizeOptions(), ctx=KitContext(scratch_dir=tmp_path))


def test_silero_unload_drops_the_cached_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """faster-whisper caches the ONNX session per process; an unload must clear it."""
    cleared: list[int] = []

    class _Cached:
        def cache_clear(self) -> None:
            cleared.append(1)

    class _VadModule:
        get_vad_model = _Cached()

    monkeypatch.setitem(sys.modules, "faster_whisper.vad", _VadModule())
    adapter = silero.SileroVad(backend=lambda: lambda pcm, options: [])
    adapter.load()
    adapter.unload()
    assert cleared == [1]


@pytest.mark.parametrize(
    ("found", "candidates", "own", "expected"),
    [
        ([("en", 0.6), ("th", 0.3)], (), (), "en"),  # a model of every language: the best score
        ([("en", 0.6), ("th", 0.3)], ("th",), (), "th"),  # held to the request's candidates
        ([("en", 0.6), ("de", 0.3)], ("th", "lo"), (), "th"),  # no candidate scored: the first candidate
        ([("en", 0.6), ("th", 0.3)], (), ("th",), "th"),  # a fine-tune: held to its own languages
        ([("en", 0.6)], (), ("th", "lo"), "th"),  # its own not scored: its first language
        ([("en", 0.6), ("lo", 0.2)], ("lo", "en"), ("th", "lo"), "lo"),  # both limits
    ],
)
def test_whisper_language_choice(found, candidates, own, expected) -> None:
    """One rule for the batch detection and the realtime path (``transcribe_pcm``)."""
    from specivo_speech.engines.whisper import _best_language

    assert _best_language(found, candidates, own) == expected

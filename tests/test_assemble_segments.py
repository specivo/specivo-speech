"""``pipeline.assemble``: chunk results into one timeline of final segments."""

from __future__ import annotations

from pathlib import Path

from specivo_speech.pipeline.assemble import MAX_SEGMENT_MS, assemble
from specivo_speech.pipeline.legacy import engine_raw
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.stages.types import AudioRef, Chunk, RecognizedChunk, RecSegment, Turn, Word

AUDIO = AudioRef(path=Path("a.flac"), duration_ms=120_000)


def _words(*spec: tuple[str, int, int]) -> tuple[Word, ...]:
    return tuple(Word(w, s, e, 0.9) for w, s, e in spec)


def _state(segments, chunks, turns=None) -> PipelineState:
    recognized = tuple(
        RecognizedChunk(c.index, "en", tuple(s for s in segments if s.chunk_index == c.index)) for c in chunks
    )
    return PipelineState(
        audio=AUDIO, chunks=tuple(chunks), recognized=recognized, segments=tuple(segments), turns=turns
    )


def test_segments_and_words_are_clamped_to_their_chunk() -> None:
    """Times are clamped to the chunk; words keep their order (they may overlap)."""
    chunk = Chunk(0, 1_000, 5_000)
    seg = RecSegment(
        0, 800, 5_400, "One two", words=_words(("One", 900, 1_500), ("two", 1_400, 5_600)), word_source="aligned"
    )
    (out,) = assemble(_state([seg], [chunk]), punctuated=False)
    assert (out.start_ms, out.end_ms) == (1_000, 5_000)
    assert [(w.start_ms, w.end_ms) for w in out.words or ()] == [(1_000, 1_500), (1_400, 5_000)]


def test_a_segment_is_split_at_sentence_ends_keeping_its_spacing() -> None:
    chunk = Chunk(0, 0, 30_000)
    words = _words(
        ("Good", 100, 400), ("morning.", 500, 900), ("How", 1_500, 1_700), ("are", 1_800, 1_900), ("you?", 2_000, 2_400)
    )
    seg = RecSegment(0, 0, 3_000, "Good morning.  How are you?", words=words, word_source="aligned")
    out = assemble(_state([seg], [chunk]), punctuated=True)
    assert [s.text for s in out] == ["Good morning.", "How are you?"]
    assert [(s.start_ms, s.end_ms) for s in out] == [(0, 900), (1_500, 3_000)]
    assert assemble(_state([seg], [chunk]), punctuated=False)[0].text == seg.text


def test_a_sentence_across_a_chunk_boundary_is_joined() -> None:
    chunks = [Chunk(0, 0, 10_000), Chunk(1, 10_500, 20_000)]
    a = RecSegment(
        0,
        8_000,
        10_000,
        "The river runs",
        text_raw="the river runs",
        words=_words(("The", 8_000, 8_300), ("river", 8_400, 9_000), ("runs", 9_100, 10_000)),
        word_source="native",
    )
    b = RecSegment(
        1, 10_500, 12_000, "slowly.", text_raw="slowly", words=_words(("slowly.", 10_500, 12_000)), word_source="native"
    )
    c = RecSegment(
        1,
        16_000,
        17_000,
        "Next one.",
        text_raw="next one",
        words=_words(("Next", 16_000, 16_400), ("one.", 16_500, 17_000)),
        word_source="native",
    )
    out = assemble(_state([a, b, c], chunks), punctuated=True)
    assert [s.text for s in out] == ["The river runs slowly.", "Next one."]
    assert out[0].text_raw == "the river runs slowly" and len(out[0].words or ()) == 4
    assert (out[0].start_ms, out[0].end_ms) == (8_000, 12_000)


def test_speakers_from_turns_split_a_segment_where_they_change() -> None:
    chunk = Chunk(0, 0, 10_000)
    words = _words(
        ("Hello", 0, 500), ("there.", 600, 1_000), ("Hi", 2_000, 2_300), ("back.", 2_400, 2_900), ("um", 9_000, 9_100)
    )
    seg = RecSegment(
        0, 0, 9_100, "Hello there. Hi back. um", text_raw="hello there hi back um", words=words, word_source="aligned"
    )
    turns = (Turn(0, 1_200, "S1"), Turn(1_900, 3_000, "S2"))
    out = assemble(_state([seg], [chunk], turns), punctuated=False)
    assert [(s.text, s.speaker) for s in out] == [("Hello there.", "S1"), ("Hi back. um", "S2")]
    assert [s.text_raw for s in out] == ["hello there", "hi back um"]


def test_a_segment_without_words_takes_the_speaker_of_its_time() -> None:
    chunk = Chunk(0, 0, 10_000)
    seg = RecSegment(0, 1_000, 4_000, "No word times")
    turns = (Turn(0, 1_500, "S2"), Turn(1_500, 5_000, "S1"))
    (out,) = assemble(_state([seg], [chunk], turns), punctuated=True)
    assert out.speaker == "S1" and out.words is None


def test_long_segments_are_capped_between_words() -> None:
    chunk = Chunk(0, 0, 120_000)
    words = _words(*((f"w{i}", i * 1_000, i * 1_000 + 500) for i in range(70)))
    text = " ".join(w.w for w in words)
    seg = RecSegment(0, 0, 69_500, text, words=words, word_source="aligned")
    out = assemble(_state([seg], [chunk]), punctuated=False)
    assert len(out) == 3 and all(s.end_ms - s.start_ms <= MAX_SEGMENT_MS for s in out)
    assert " ".join(s.text for s in out) == text


def test_the_legacy_shape_for_the_transcript() -> None:
    chunk = Chunk(0, 0, 10_000)
    seg = RecSegment(0, 1_234, 2_000, "Hi.", words=_words(("Hi.", 1_234, 2_000)), word_source="aligned", speaker="S1")
    raw = engine_raw(_state([seg], [chunk]), [seg])
    assert raw["detected_language"] == "en"
    assert raw["result"]["segments"][0] == {
        "start": 1.234,
        "end": 2.0,
        "text": "Hi.",
        "text_raw": None,
        "speaker": "S1",
        "words": [{"w": "Hi.", "start": 1.234, "end": 2.0, "conf": 0.9}],
    }

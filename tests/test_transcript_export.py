"""Exports of a version 1 transcript (``transcript/cues.py``, ``transcript/export.py``):
cue splitting, WebVTT, SubRip and plain text."""

from __future__ import annotations

import random
from typing import Any

import pytest

from specivo_speech.transcript import v1
from specivo_speech.transcript.cues import Limits, grapheme_boundary, segment_cues
from specivo_speech.transcript.export import Options, View, to_srt, to_txt, to_vtt, two_lines

LIMITS = Limits(max_cue_ms=7000, max_line_chars=84)


def _segment(i: int, start: int, end: int, text: str, speaker: str | None = None, **more: Any) -> v1.Segment:
    values: dict[str, Any] = {
        "id": i,
        "start_ms": start,
        "end_ms": end,
        "speaker": speaker,
        "language": "en",
        "text": text,
        "text_raw": None,
        "confidence": None,
        "words": None,
        "word_timings": "unavailable",
        **more,
    }
    return v1.Segment(**values)


def _words(text: str, start: int, step: int) -> list[v1.Word]:
    return [
        v1.Word(w=w, start_ms=start + i * step, end_ms=start + i * step + step - 50, conf=None)
        for i, w in enumerate(text.split())
    ]


SPEAKERS = [
    v1.Speaker(id="S1", label="Speaker 1", speech_ms=0, segment_count=0),
    v1.Speaker(id="S2", label="Speaker 2", speech_ms=0, segment_count=0),
]


def _view(*segments: v1.Segment, speakers: list[v1.Speaker] | None = None) -> View:
    return View(list(segments), SPEAKERS if speakers is None else speakers)


class TestCues:
    def test_a_short_segment_is_one_cue(self) -> None:
        (cue,) = segment_cues(_segment(0, 1000, 2500, "Good evening.", "S1"), LIMITS)
        assert (cue.start_ms, cue.end_ms, cue.text, cue.speaker) == (1000, 2500, "Good evening.", "S1")

    def test_split_between_words_by_time(self) -> None:
        text = " ".join(f"word{i}" for i in range(12))
        seg = _segment(0, 0, 12_000, text, words=_words(text, 0, 1000), word_timings="aligned")
        cues = segment_cues(seg, LIMITS)
        assert [(c.start_ms, c.end_ms) for c in cues] == [(0, 7000), (7000, 12_000)]
        assert " ".join(c.text for c in cues) == text
        assert all(c.end_ms - c.start_ms <= 7000 for c in cues)

    def test_split_between_words_by_length(self) -> None:
        text = "The quarterly report shows steady growth across every region, and the team will review it on Friday."
        seg = _segment(0, 0, 6000, text, words=_words(text, 0, 300), word_timings="aligned")
        cues = segment_cues(seg, Limits(max_cue_ms=7000, max_line_chars=40))
        assert all(len(c.text) <= 40 for c in cues) and len(cues) == 3
        assert " ".join(c.text for c in cues) == text
        assert cues[0].start_ms == 0 and cues[-1].end_ms == 6000
        assert all(a.end_ms == b.start_ms for a, b in zip(cues, cues[1:], strict=False))

    def test_words_not_found_in_the_text_fall_back_to_length(self) -> None:
        text = "alpha beta gamma delta epsilon zeta eta theta iota kappa"
        words = _words("other words entirely here", 0, 3000)
        cues = segment_cues(_segment(0, 0, 20_000, text, words=words, word_timings="aligned"), LIMITS)
        assert len(cues) == 4 and " ".join(c.text for c in cues) == text
        assert all(c.end_ms - c.start_ms <= 7000 for c in cues)

    def test_proportional_split_keeps_words_whole(self) -> None:
        text = "Internationalisation matters greatly"
        cues = segment_cues(_segment(0, 0, 30_000, text), LIMITS)
        assert [c.text for c in cues] == ["Internationalisation", "matters", "greatly"]
        assert cues[0].start_ms == 0 and cues[-1].end_ms == 30_000

    def test_a_short_text_over_a_long_time_stays_one_cue(self) -> None:
        (cue,) = segment_cues(_segment(0, 0, 40_000, "Hm."), LIMITS)
        assert (cue.text, cue.end_ms) == ("Hm.", 40_000)

    def test_text_without_spaces_is_cut_between_graphemes(self) -> None:
        text = "今日はとても良い天気ですね。明日も晴れるといいですね。" * 4
        cues = segment_cues(_segment(0, 0, 20_000, text, language="ja"), LIMITS)
        assert len(cues) >= 3 and "".join(c.text for c in cues) == text
        assert all(c.end_ms - c.start_ms <= 7000 for c in cues)

    def test_thai_marks_stay_with_their_letter(self) -> None:
        text = "สวัสดีครับวันนี้อากาศดีมาก" * 6
        cues = segment_cues(_segment(0, 0, 30_000, text, language="th"), LIMITS)
        assert "".join(c.text for c in cues) == text
        for cue in cues:
            assert cue.text[0] not in "ัิีึืุู็่้๊๋์"

    @pytest.mark.parametrize(
        ("text", "at", "expected"),
        [
            ("ab\u0301c", 2, 1),  # not before a combining mark: back to the cluster's start
            ("a\U0001f469\u200d\U0001f4bbb", 3, 1),  # not around a zero width joiner
            ("x\U0001f1f9\U0001f1edy", 2, 1),  # not inside a flag
            ("abc", 1, 1),
        ],
    )
    def test_grapheme_boundaries(self, text: str, at: int, expected: int) -> None:
        assert grapheme_boundary(text, at, 0) == expected

    def test_grapheme_boundary_moves_forward_above_the_floor(self) -> None:
        assert grapheme_boundary("ab\u0301c", 2, 1) == 3


class TestCueProperties:
    """Found in review: cues of no length, cues stretched over a pause, cut emoji."""

    def test_a_word_at_the_segment_end_makes_no_empty_cue(self) -> None:
        words = [
            v1.Word(w="one", start_ms=0, end_ms=3000, conf=None),
            v1.Word(w="two", start_ms=3000, end_ms=6000, conf=None),
            v1.Word(w="three", start_ms=6000, end_ms=9000, conf=None),
            v1.Word(w="four", start_ms=10_000, end_ms=10_000, conf=None),
        ]
        seg = _segment(0, 0, 10_000, "one two three four", words=words, word_timings="aligned")
        cues = segment_cues(seg, Limits(max_cue_ms=9500, max_line_chars=84))
        assert all(c.end_ms > c.start_ms for c in cues)
        assert " ".join(c.text for c in cues) == "one two three four"

    def test_a_cue_before_a_pause_ends_soon_after_its_last_word(self) -> None:
        words = [
            v1.Word(w="a", start_ms=0, end_ms=500, conf=None),
            v1.Word(w="b", start_ms=600, end_ms=1000, conf=None),
            v1.Word(w="c", start_ms=19_000, end_ms=19_500, conf=None),
        ]
        cues = segment_cues(_segment(0, 0, 19_500, "a b c", words=words, word_timings="aligned"), LIMITS)
        assert [(c.start_ms, c.end_ms, c.text) for c in cues] == [(0, 1500, "a b"), (19_000, 19_500, "c")]

    def test_skin_tone_modifiers_stay_with_their_emoji(self) -> None:
        text = "\U0001f44d\U0001f3fd" * 60
        cues = segment_cues(_segment(0, 0, 30_000, text), Limits(max_cue_ms=7000, max_line_chars=21))
        assert "".join(c.text for c in cues) == text
        assert all(not c.text.startswith("\U0001f3fd") for c in cues)

    def test_random_segments(self) -> None:
        rng = random.Random(7)
        alphabet = ["a", "b", "word", "longerword", " ", " ", "\u0e2a\u0e27\u0e31", "\u4f1a", "x\u0301"]
        alphabet.append("\U0001f469\u200d\U0001f4bb")
        for _ in range(3000):
            text = " ".join("".join(rng.choices(alphabet, k=rng.randint(1, 60))).split())
            if not text:
                continue
            start = rng.randint(0, 100_000)
            seg = _segment(0, start, start + rng.choice([1, 5, 82, 900, 7000, 30_000, 120_000]), text)
            limits = Limits(max_cue_ms=rng.choice([1000, 7000, 60_000]), max_line_chars=rng.choice([20, 42, 84]))
            cues = segment_cues(seg, limits)
            assert all(c.end_ms > c.start_ms and c.text for c in cues), (text, seg.end_ms - seg.start_ms)
            assert all(a.end_ms <= b.start_ms for a, b in zip(cues, cues[1:], strict=False))
            assert cues[0].start_ms == seg.start_ms and cues[-1].end_ms == seg.end_ms
            assert " ".join(" ".join(c.text for c in cues).split()) == " ".join(text.split()) or "".join(
                c.text for c in cues
            ).replace(" ", "") == text.replace(" ", "")


class TestVtt:
    def test_voice_spans_and_times(self) -> None:
        view = _view(_segment(0, 1000, 2500, "Good evening.", "S1"), _segment(1, 3_600_000, 3_601_250, "Late.", "S2"))
        assert to_vtt(view, Options()) == (
            "WEBVTT\n\n"
            "00:00:01.000 --> 00:00:02.500\n<v Speaker 1>Good evening.</v>\n\n"
            "01:00:00.000 --> 01:00:01.250\n<v Speaker 2>Late.</v>\n"
        )

    def test_without_speakers_and_escaped(self) -> None:
        view = _view(_segment(0, 0, 1000, "Use <b> & --> here"))
        assert to_vtt(view, Options()) == "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nUse &lt;b&gt; &amp; --&gt; here\n"

    def test_speakers_off(self) -> None:
        view = _view(_segment(0, 0, 1000, "Hi.", "S1"))
        assert "<v" not in to_vtt(view, Options(speakers=False))

    def test_two_lines(self) -> None:
        assert two_lines("short text", 84) == "short text"
        long = "The quarterly report shows steady growth across every region today"
        assert two_lines(long, 84) == "The quarterly report shows steady\ngrowth across every region today"
        assert two_lines("無" * 60, 84) == "無" * 60

    def test_empty(self) -> None:
        assert to_vtt(_view(), Options()) == "WEBVTT\n"


class TestSrt:
    def test_numbered_cues_with_a_prefix_on_every_cue(self) -> None:
        text = " ".join(f"word{i}" for i in range(12))
        seg = _segment(0, 0, 12_000, text, "S1", words=_words(text, 0, 1000), word_timings="aligned")
        out = to_srt(_view(seg, _segment(1, 12_500, 13_000, "Yes.", "S2")), Options())
        assert out == (
            "1\n00:00:00,000 --> 00:00:07,000\nSpeaker 1: word0 word1 word2 word3 word4 word5 word6\n\n"
            "2\n00:00:07,000 --> 00:00:12,000\nSpeaker 1: word7 word8 word9 word10 word11\n\n"
            "3\n00:00:12,500 --> 00:00:13,000\nSpeaker 2: Yes.\n"
        )

    def test_escaped(self) -> None:
        out = to_srt(_view(_segment(0, 0, 1000, r"<i>x</i> {\an8} & y")), Options())
        assert out.endswith("&lt;i&gt;x&lt;/i&gt; &#123;\\an8} &amp; y\n")

    def test_empty(self) -> None:
        assert to_srt(_view(), Options()) == ""


class TestTxt:
    def test_one_paragraph_per_speaker_turn(self) -> None:
        view = _view(
            _segment(0, 15_000, 16_000, "Hello.", "S1"),
            _segment(1, 16_000, 17_000, "How are you?", "S1"),
            _segment(2, 17_500, 18_000, "Fine.", "S2"),
        )
        assert to_txt(view, Options()) == "[00:00:15] Speaker 1: Hello. How are you?\n\n[00:00:17] Speaker 2: Fine.\n"
        assert to_txt(view, Options(timestamps=False)) == "Speaker 1: Hello. How are you?\n\nSpeaker 2: Fine.\n"

    def test_without_speakers_the_time_has_its_own_line(self) -> None:
        view = _view(_segment(0, 61_000, 62_000, "One."), _segment(1, 63_000, 64_000, "Two."), speakers=[])
        assert to_txt(view, Options()) == "[00:01:01]\nOne. Two.\n"
        assert to_txt(view, Options(timestamps=False)) == "One. Two.\n"

    def test_a_long_turn_is_broken_into_paragraphs(self) -> None:
        sentence = "This sentence is exactly fifty characters long ok."
        segments = [_segment(i, i * 4000, i * 4000 + 3000, sentence, "S1") for i in range(60)]
        out = to_txt(_view(*segments), Options())
        paragraphs = out.strip().split("\n\n")
        assert len(paragraphs) == 2 and all(p.startswith("[") and "Speaker 1: " in p for p in paragraphs)

    def test_empty(self) -> None:
        assert to_txt(_view(), Options()) == ""

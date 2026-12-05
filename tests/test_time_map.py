"""Time maps of edits: ``core.timemap`` together with the range rules of ``core.edits``.

Pure unit tests: examples for cut maps, for ``edits.apply`` and for ``map_range``, and
Hypothesis properties for the invariants every map must hold.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from specivo_speech.core import edits, timemap
from specivo_speech.core.edits import Action, InvalidRanges, Range
from specivo_speech.core.timemap import Ids, TimeMap

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "schemas" / "speech-time-map-1.json").read_text())
IDS = Ids(job_id=uuid.UUID(int=1), source_file_id=uuid.UUID(int=2), output_file_id=uuid.UUID(int=3))

PROPS = settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])

Ranges = list[tuple[str, int, int]]


# -- helpers -----------------------------------------------------------------------------------


def out_length(source: int, ranges: Ranges) -> int:
    return source - sum(end - start for kind, start, end in ranges if kind == "cut")


def make_map(source: int, ranges: Ranges) -> dict[str, Any]:
    return timemap.for_edit(
        IDS, source_duration_ms=source, output_duration_ms=out_length(source, ranges), ranges=ranges
    )


def spans_of(source: int, ranges: Ranges) -> list[dict[str, Any]]:
    return timemap.spans_for_ranges(source, ranges)


def mapped(source: int, ranges: Ranges, points: list[int]) -> list[int]:
    spans = spans_of(source, ranges)
    return [timemap.map_time(spans, t) for t in points]


def as_ranges(applied: edits.Applied) -> Ranges:
    return [(str(r.action), r.start_ms, r.end_ms) for r in applied.ranges]


def interesting_points(spans: list[dict[str, Any]]) -> list[int]:
    """Every span edge and its neighbours, inside the source."""
    end = spans[-1]["src_end_ms"]
    points = {0, end}
    for s in spans:
        for edge in (s["src_start_ms"], s["src_end_ms"]):
            points.update(p for p in (edge - 1, edge, edge + 1) if 0 <= p <= end)
    return sorted(points)


# -- strategies --------------------------------------------------------------------------------

KINDS = st.sampled_from(["silence", "beep", "cut"])


@st.composite
def edit_case(draw: st.DrawFn, kinds: st.SearchStrategy[str] = KINDS, min_source: int = 1) -> tuple[int, Ranges]:
    """A source length and sorted ranges inside it that may touch (gap 0)."""
    source = draw(st.integers(min_value=min_source, max_value=100_000))
    steps = draw(st.lists(st.tuples(st.integers(0, 3000), st.integers(1, 3000), kinds), max_size=12))
    ranges: Ranges = []
    pos = 0
    for gap, length, kind in steps:
        start, end = pos + gap, pos + gap + length
        if end > source:
            break
        ranges.append((kind, start, end))
        pos = end
    return source, ranges


@st.composite
def raw_ranges(draw: st.DrawFn) -> tuple[int, list[Range]]:
    """A duration and unordered raw ranges: disjoint across actions, overlapping within
    one, some ending past the end. Ranges that start past the end are dropped."""
    duration = draw(st.integers(min_value=1, max_value=5000))
    steps = draw(
        st.lists(
            st.tuples(st.integers(0, 400), st.integers(1, 400), st.sampled_from(list(Action)), st.booleans()),
            min_size=1,
            max_size=10,
        )
    )
    found: list[Range] = []
    pos = 0
    for gap, length, action, twin in steps:
        start = pos + gap
        if start >= duration:
            break
        found.append(Range(start, start + length, action))
        if (
            twin and start + length // 2 < duration
        ):  # a second range of the same action inside the first: same-action overlap
            found.append(Range(start + length // 2, start + length, action))
        pos = start + length
    return duration, draw(st.permutations(found))


def pad_strategy() -> st.SearchStrategy[int]:
    return st.integers(min_value=0, max_value=300)


# -- 1. cut maps: examples ---------------------------------------------------------------------


class TestCutMap:
    def test_points_around_one_cut(self) -> None:
        # Cut [100, 200) of a 1000 ms source: 900 ms output.
        got = mapped(1000, [("cut", 100, 200)], [0, 99, 100, 150, 199, 200, 201, 1000])
        assert got == [0, 99, 100, 100, 100, 100, 101, 900]

    def test_spans_of_one_cut(self) -> None:
        spans = spans_of(1000, [("cut", 100, 200)])
        assert [(s["kind"], s["src_start_ms"], s["src_end_ms"], s["out_start_ms"], s["out_end_ms"]) for s in spans] == [
            ("keep", 0, 100, 0, 100),
            ("cut", 100, 200, 100, 100),
            ("keep", 200, 1000, 100, 900),
        ]

    def test_cut_at_file_start(self) -> None:
        got = mapped(500, [("cut", 0, 100)], [0, 50, 100, 101, 500])
        assert got == [0, 0, 0, 1, 400]

    def test_cut_at_file_end(self) -> None:
        got = mapped(500, [("cut", 400, 500)], [0, 399, 400, 450, 500])
        assert got == [0, 399, 400, 400, 400]

    def test_cut_at_both_ends(self) -> None:
        got = mapped(500, [("cut", 0, 50), ("cut", 450, 500)], [0, 50, 51, 449, 450, 500])
        assert got == [0, 0, 1, 399, 400, 400]

    def test_two_touching_cuts_act_as_one(self) -> None:
        touching = mapped(1000, [("cut", 100, 200), ("cut", 200, 300)], [99, 100, 200, 250, 299, 300, 301, 1000])
        merged = mapped(1000, [("cut", 100, 300)], [99, 100, 200, 250, 299, 300, 301, 1000])
        assert touching == merged == [99, 100, 100, 100, 100, 100, 101, 800]

    def test_cut_touching_silence(self) -> None:
        ranges = [("silence", 100, 200), ("cut", 200, 300)]
        spans = spans_of(1000, ranges)
        assert [s["kind"] for s in spans] == ["keep", "silence", "cut", "keep"]
        assert mapped(1000, ranges, [100, 199, 200, 250, 300, 1000]) == [100, 199, 200, 200, 200, 900]

    def test_silence_touching_cut_on_the_left(self) -> None:
        ranges = [("cut", 100, 200), ("silence", 200, 300)]
        # The silence starts at the cut point and keeps its length.
        assert mapped(1000, ranges, [100, 200, 250, 299, 300, 1000]) == [100, 100, 150, 199, 200, 900]

    def test_several_cuts(self) -> None:
        ranges = [("cut", 10, 20), ("cut", 30, 50), ("cut", 100, 101)]
        got = mapped(200, ranges, [0, 9, 10, 20, 29, 30, 50, 99, 100, 101, 200])
        assert got == [0, 9, 10, 10, 19, 20, 20, 69, 70, 70, 169]

    def test_edge_points_of_every_cut(self) -> None:
        """A point exactly at a cut's start is in the cut; exactly at its end, after it."""
        ranges = [("cut", 10, 20), ("cut", 30, 50)]
        spans = spans_of(100, ranges)
        assert timemap.map_time(spans, 10) == timemap.map_time(spans, 15) == 10
        assert timemap.map_time(spans, 20) == 10  # first kept moment after the cut
        assert timemap.map_time(spans, 30) == 20
        assert timemap.map_time(spans, 50) == 20

    def test_cut_of_the_whole_file(self) -> None:
        """One cut over the whole source: a single cut span and an empty output; every
        moment maps to 0, no range has anything left, and the map is still valid."""
        spans = spans_of(1000, [("cut", 0, 1000)])
        assert [s["kind"] for s in spans] == ["cut"]
        assert (spans[0]["out_start_ms"], spans[0]["out_end_ms"]) == (0, 0)
        assert mapped(1000, [("cut", 0, 1000)], [0, 500, 1000]) == [0, 0, 0]
        assert timemap.map_range(spans, 0, 1000) is None
        doc = make_map(1000, [("cut", 0, 1000)])
        assert doc["output_duration_ms"] == 0
        assert doc["identity"] is False
        jsonschema.validate(doc, SCHEMA)

    def test_no_ranges_is_one_keep_span(self) -> None:
        spans = spans_of(750, [])
        assert [(s["kind"], s["src_start_ms"], s["src_end_ms"], s["out_end_ms"]) for s in spans] == [
            ("keep", 0, 750, 750)
        ]

    def test_ranges_covering_everything_have_no_keep(self) -> None:
        spans = spans_of(300, [("silence", 0, 100), ("beep", 100, 200), ("cut", 200, 300)])
        assert [s["kind"] for s in spans] == ["silence", "beep", "cut"]
        assert spans[-1]["out_end_ms"] == 200

    @pytest.mark.parametrize(
        "ranges",
        [
            [("cut", 100, 200), ("cut", 150, 250)],  # overlap
            [("cut", 200, 300), ("cut", 100, 150)],  # out of order
            [("cut", 100, 1001)],  # past the end
            [("cut", 100, 100)],  # empty
            [("keep", 100, 200)],  # keep is not a range kind
        ],
    )
    def test_bad_ranges_are_refused(self, ranges: Ranges) -> None:
        with pytest.raises(ValueError, match="out of order or out of"):
            timemap.spans_for_ranges(1000, ranges)

    def test_map_time_outside_the_source_is_refused(self) -> None:
        spans = spans_of(1000, [("cut", 100, 200)])
        with pytest.raises(ValueError, match="outside the source"):
            timemap.map_time(spans, 1001)
        with pytest.raises(ValueError, match="outside the source"):
            timemap.map_time(spans, -1)


# -- 2. edits.apply into the time map ----------------------------------------------------------


def applied(ranges: list[Range], pad: int = 0, duration: int = 1000) -> Ranges:
    return as_ranges(edits.apply(ranges, pad, duration))


class TestApplyIntoMap:
    def test_same_action_overlap_merges(self) -> None:
        got = applied([Range(100, 300, Action.CUT), Range(200, 400, Action.CUT)])
        assert got == [("cut", 100, 400)]
        assert mapped(1000, got, [100, 400, 1000]) == [100, 100, 700]

    def test_same_action_touching_merges(self) -> None:
        assert applied([Range(100, 200, Action.BEEP), Range(200, 300, Action.BEEP)]) == [("beep", 100, 300)]

    def test_range_inside_another_of_same_action(self) -> None:
        assert applied([Range(100, 500, Action.SILENCE), Range(200, 300, Action.SILENCE)]) == [("silence", 100, 500)]

    def test_different_action_overlap_is_refused(self) -> None:
        with pytest.raises(InvalidRanges) as caught:
            edits.apply([Range(100, 300, Action.CUT), Range(200, 400, Action.SILENCE)], 0, 1000)
        assert caught.value.problems  # names the conflicting operations

    def test_different_action_overlap_is_refused_in_any_order(self) -> None:
        a, b = Range(100, 300, Action.CUT), Range(200, 400, Action.BEEP)
        for given_ranges in ([a, b], [b, a]):
            with pytest.raises(InvalidRanges):
                edits.apply(given_ranges, 0, 1000)

    def test_touching_different_actions_stay_separate(self) -> None:
        got = applied([Range(100, 200, Action.SILENCE), Range(200, 300, Action.CUT)])
        assert got == [("silence", 100, 200), ("cut", 200, 300)]
        spans = spans_of(1000, got)
        assert [s["kind"] for s in spans] == ["keep", "silence", "cut", "keep"]

    def test_ranges_given_out_of_order(self) -> None:
        shuffled = [Range(500, 600, Action.CUT), Range(0, 50, Action.SILENCE), Range(200, 250, Action.BEEP)]
        assert applied(shuffled) == [("silence", 0, 50), ("beep", 200, 250), ("cut", 500, 600)]

    def test_padding_widens_both_sides(self) -> None:
        assert applied([Range(100, 200, Action.CUT)], pad=30) == [("cut", 70, 230)]

    def test_padding_stops_at_zero_and_the_end(self) -> None:
        got = applied([Range(10, 20, Action.SILENCE), Range(980, 995, Action.SILENCE)], pad=50)
        assert got == [("silence", 0, 70), ("silence", 930, 1000)]

    def test_padding_merges_same_action_ranges_that_meet(self) -> None:
        assert applied([Range(100, 200, Action.CUT), Range(260, 300, Action.CUT)], pad=40) == [("cut", 60, 340)]

    def test_padding_of_different_actions_meets_halfway(self) -> None:
        got = applied([Range(0, 10, Action.CUT), Range(20, 30, Action.SILENCE)], pad=100, duration=50)
        assert got == [("cut", 0, 15), ("silence", 15, 50)]

    def test_padding_halfway_with_an_odd_gap(self) -> None:
        got = applied([Range(0, 10, Action.CUT), Range(21, 30, Action.BEEP)], pad=100, duration=50)
        assert got == [("cut", 0, 15), ("beep", 15, 50)]

    def test_padding_next_to_a_touching_range_of_another_action_does_not_move(self) -> None:
        got = applied([Range(100, 200, Action.CUT), Range(200, 300, Action.SILENCE)], pad=50)
        assert got == [("cut", 50, 200), ("silence", 200, 350)]

    def test_padding_never_enters_the_other_action_across_a_same_action_neighbour(self) -> None:
        ranges = [Range(0, 10, Action.CUT), Range(40, 50, Action.SILENCE), Range(60, 70, Action.SILENCE)]
        got = applied(ranges, pad=100, duration=100)
        assert got[0] == ("cut", 0, 25)
        assert got[1] == ("silence", 25, 100)

    def test_end_past_the_duration_is_clamped(self) -> None:
        result = edits.apply([Range(900, 1500, Action.CUT)], 0, 1000)
        assert as_ranges(result) == [("cut", 900, 1000)]
        assert result.clamped == 1

    def test_start_at_or_after_the_end_is_refused(self) -> None:
        for start in (1000, 1001):
            with pytest.raises(InvalidRanges):
                edits.apply([Range(start, start + 10, Action.CUT)], 0, 1000)

    def test_applied_cut_to_time_map_and_document(self) -> None:
        got = applied([Range(300, 400, Action.CUT), Range(350, 450, Action.CUT), Range(0, 20, Action.SILENCE)], pad=10)
        total = edits.total_cut_ms(Range(s, e, Action(k)) for k, s, e in got)
        doc = make_map(1000, got)
        assert doc["output_duration_ms"] == 1000 - total == 830
        assert doc["spans"][-1]["out_end_ms"] == 830
        jsonschema.validate(doc, SCHEMA)


# -- 3. map_range and identity -----------------------------------------------------------------


class TestMapRange:
    SPANS = spans_of(1000, [("cut", 100, 200), ("cut", 400, 500)])

    def test_range_wholly_inside_a_cut_is_gone(self) -> None:
        assert timemap.map_range(self.SPANS, 120, 180) is None
        assert timemap.map_range(self.SPANS, 100, 200) is None
        assert timemap.map_range(self.SPANS, 150, 150) is None

    def test_range_outside_cuts_is_shifted(self) -> None:
        assert timemap.map_range(self.SPANS, 0, 50) == (0, 50)
        assert timemap.map_range(self.SPANS, 250, 350) == (150, 250)
        assert timemap.map_range(self.SPANS, 600, 1000) == (400, 800)

    def test_range_straddling_the_start_of_a_cut_shrinks(self) -> None:
        assert timemap.map_range(self.SPANS, 50, 150) == (50, 100)

    def test_range_straddling_the_end_of_a_cut_shrinks(self) -> None:
        assert timemap.map_range(self.SPANS, 150, 250) == (100, 150)

    def test_range_over_a_whole_cut_shrinks_by_its_length(self) -> None:
        assert timemap.map_range(self.SPANS, 50, 250) == (50, 150)

    def test_range_over_two_cuts_shrinks_by_both(self) -> None:
        start, end = timemap.map_range(self.SPANS, 0, 1000) or (0, 0)
        assert end - start == 800

    @pytest.mark.parametrize("kind", ["silence", "beep"])
    def test_silence_or_beep_only_map_is_the_identity(self, kind: str) -> None:
        ranges = [(kind, 100, 200), (kind, 200, 350), (kind, 600, 900)]
        doc = make_map(1000, ranges)
        assert doc["identity"] is True
        assert doc["output_duration_ms"] == 1000
        spans = doc["spans"]
        assert all(timemap.map_time(spans, t) == t for t in (0, 99, 100, 199, 200, 350, 599, 600, 899, 900, 1000))
        assert timemap.map_range(spans, 150, 700) == (150, 700)

    def test_a_cut_makes_the_map_not_identity(self) -> None:
        assert make_map(1000, [("silence", 0, 10), ("cut", 500, 510)])["identity"] is False

    def test_is_linear(self) -> None:
        assert [timemap.is_linear(k) for k in ("keep", "silence", "beep", "cut", "other")] == [
            True,
            True,
            True,
            False,
            False,
        ]


# -- 4. properties -----------------------------------------------------------------------------


def assert_spans_cover(source: int, spans: list[dict[str, Any]]) -> None:
    assert spans[0]["src_start_ms"] == 0
    assert spans[-1]["src_end_ms"] == source
    for prev, nxt in zip(spans, spans[1:], strict=False):
        assert prev["src_end_ms"] == nxt["src_start_ms"]
        assert prev["out_end_ms"] == nxt["out_start_ms"]
    assert spans[0]["out_start_ms"] == 0
    for s in spans:
        assert s["src_start_ms"] < s["src_end_ms"] or (s["src_start_ms"] == 0 == s["src_end_ms"])
        length = s["src_end_ms"] - s["src_start_ms"]
        assert s["out_end_ms"] - s["out_start_ms"] == (length if timemap.is_linear(s["kind"]) else 0)


class TestMapProperties:
    @PROPS
    @given(case=edit_case())
    def test_spans_cover_the_source_and_the_output_is_contiguous(self, case: tuple[int, Ranges]) -> None:
        source, ranges = case
        assert_spans_cover(source, spans_of(source, ranges))

    @PROPS
    @given(case=edit_case())
    def test_output_length_is_source_minus_cuts(self, case: tuple[int, Ranges]) -> None:
        source, ranges = case
        spans = spans_of(source, ranges)
        assert spans[-1]["out_end_ms"] == out_length(source, ranges)

    @PROPS
    @given(case=edit_case())
    def test_ends_map_to_ends(self, case: tuple[int, Ranges]) -> None:
        source, ranges = case
        spans = spans_of(source, ranges)
        assert timemap.map_time(spans, 0) == 0
        assert timemap.map_time(spans, source) == out_length(source, ranges)

    @PROPS
    @given(case=edit_case(), extra=st.lists(st.integers(0, 100_000), max_size=20))
    def test_map_time_is_monotonic(self, case: tuple[int, Ranges], extra: list[int]) -> None:
        source, ranges = case
        spans = spans_of(source, ranges)
        points = sorted({*interesting_points(spans), *(t for t in extra if t <= source)})
        values = [timemap.map_time(spans, t) for t in points]
        assert values == sorted(values)

    @PROPS
    @given(case=edit_case(), pick=st.integers(min_value=0))
    def test_linear_spans_move_one_for_one(self, case: tuple[int, Ranges], pick: int) -> None:
        source, ranges = case
        spans = spans_of(source, ranges)
        linear = [s for s in spans if timemap.is_linear(s["kind"])]
        assume(linear)
        s = linear[pick % len(linear)]
        t = s["src_start_ms"] + pick % (s["src_end_ms"] - s["src_start_ms"])
        assert timemap.map_time(spans, t + 1) - timemap.map_time(spans, t) == 1
        assert timemap.map_time(spans, t) == s["out_start_ms"] + t - s["src_start_ms"]

    @PROPS
    @given(case=edit_case(), pick=st.integers(min_value=0))
    def test_every_moment_of_a_cut_maps_to_its_out_point(self, case: tuple[int, Ranges], pick: int) -> None:
        source, ranges = case
        spans = spans_of(source, ranges)
        cuts = [s for s in spans if s["kind"] == "cut"]
        assume(cuts)
        c = cuts[pick % len(cuts)]
        t = c["src_start_ms"] + pick % (c["src_end_ms"] - c["src_start_ms"])
        assert timemap.map_time(spans, t) == c["out_start_ms"] == c["out_end_ms"]
        assert timemap.map_range(spans, c["src_start_ms"], c["src_end_ms"]) is None

    @PROPS
    @given(case=edit_case(kinds=st.sampled_from(["silence", "beep"])), t=st.integers(min_value=0))
    def test_silence_and_beep_edits_are_the_identity(self, case: tuple[int, Ranges], t: int) -> None:
        source, ranges = case
        doc = make_map(source, ranges)
        assert doc["identity"] is True
        assert doc["output_duration_ms"] == source
        t %= source + 1
        assert timemap.map_time(doc["spans"], t) == t

    @PROPS
    @given(case=edit_case())
    def test_document_validates_against_the_schema(self, case: tuple[int, Ranges]) -> None:
        source, ranges = case
        doc = make_map(source, ranges)
        jsonschema.validate(doc, SCHEMA)
        parsed = TimeMap.model_validate(doc)
        assert parsed.identity == all(k != "cut" for k, _, _ in ranges)

    @PROPS
    @given(case=edit_case(), data=st.data())
    def test_map_range_shrinks_by_the_cut_part(self, case: tuple[int, Ranges], data: st.DataObject) -> None:
        source, ranges = case
        spans = spans_of(source, ranges)
        start = data.draw(st.integers(0, source))
        end = data.draw(st.integers(start, source))
        cut_part = sum(max(0, min(end, e) - max(start, s)) for k, s, e in ranges if k == "cut")
        got = timemap.map_range(spans, start, end)
        if end - start == cut_part:
            assert got is None
        else:
            assert got is not None
            assert got[1] - got[0] == end - start - cut_part


def assert_applied_rules(duration: int, given_ranges: list[Range], result: edits.Applied) -> None:
    out = list(result.ranges)
    assert out == sorted(out)
    for r in out:
        assert 0 <= r.start_ms < r.end_ms <= duration
    for prev, nxt in zip(out, out[1:], strict=False):
        if prev.action == nxt.action:
            assert prev.end_ms < nxt.start_ms  # merged when touching or overlapping
        else:
            assert prev.end_ms <= nxt.start_ms
    for g in given_ranges:
        end = min(g.end_ms, duration)
        assert any(r.action == g.action and r.start_ms <= g.start_ms and end <= r.end_ms for r in out)
    for r in out:  # padding never enters a range of another action, as given
        for g in given_ranges:
            if g.action != r.action:
                assert r.end_ms <= g.start_ms or g.end_ms <= r.start_ms


class TestApplyProperties:
    @PROPS
    @given(case=raw_ranges(), pad=pad_strategy())
    def test_applied_ranges_obey_the_rules(self, case: tuple[int, list[Range]], pad: int) -> None:
        duration, given_ranges = case
        assume(given_ranges)
        assert_applied_rules(duration, given_ranges, edits.apply(given_ranges, pad, duration))

    @PROPS
    @given(case=raw_ranges(), pad=pad_strategy())
    def test_applied_ranges_make_a_valid_map(self, case: tuple[int, list[Range]], pad: int) -> None:
        duration, given_ranges = case
        assume(given_ranges)
        got = as_ranges(edits.apply(given_ranges, pad, duration))
        doc = make_map(duration, got)
        assert_spans_cover(duration, doc["spans"])
        assert doc["output_duration_ms"] == doc["spans"][-1]["out_end_ms"]
        jsonschema.validate(doc, SCHEMA)

    @PROPS
    @given(case=raw_ranges(), pad=pad_strategy())
    def test_apply_is_independent_of_the_order_given(self, case: tuple[int, list[Range]], pad: int) -> None:
        duration, given_ranges = case
        assume(given_ranges)
        assert edits.apply(given_ranges, pad, duration) == edits.apply(sorted(given_ranges), pad, duration)

    @PROPS
    @given(case=raw_ranges())
    def test_apply_without_padding_is_idempotent(self, case: tuple[int, list[Range]]) -> None:
        duration, given_ranges = case
        assume(given_ranges)
        once = edits.apply(given_ranges, 0, duration)
        assert edits.apply(list(once.ranges), 0, duration).ranges == once.ranges

    @PROPS
    @given(
        duration=st.integers(1, 2000),
        a=st.tuples(st.integers(0, 2000), st.integers(1, 500)),
        b=st.tuples(st.integers(0, 2000), st.integers(1, 500)),
    )
    def test_overlapping_different_actions_are_refused(
        self, duration: int, a: tuple[int, int], b: tuple[int, int]
    ) -> None:
        first, second = Range(a[0], a[0] + a[1], Action.CUT), Range(b[0], b[0] + b[1], Action.SILENCE)
        overlap = first.start_ms < second.end_ms and second.start_ms < first.end_ms
        assume(overlap)
        with pytest.raises(InvalidRanges):
            edits.apply([first, second], 0, duration)


# -- 5. composition ----------------------------------------------------------------------------


class TestComposition:
    def test_two_cuts_in_a_row(self) -> None:
        first = spans_of(1000, [("cut", 100, 200)])  # output 900
        second = spans_of(900, [("cut", 0, 50)])  # output 850
        composed = [timemap.map_time(second, timemap.map_time(first, t)) for t in (0, 99, 100, 200, 250, 1000)]
        assert composed == [0, 49, 50, 50, 100, 850]

    @PROPS
    @given(case=edit_case(), data=st.data())
    def test_composed_map_is_monotonic_with_matching_ends(self, case: tuple[int, Ranges], data: st.DataObject) -> None:
        source, ranges_a = case
        middle = out_length(source, ranges_a)
        assume(middle >= 1)
        ranges_b = data.draw(edit_case_on(middle))
        spans_a = spans_of(source, ranges_a)
        spans_b = spans_of(middle, ranges_b)
        points = interesting_points(spans_a)
        values = [timemap.map_time(spans_b, timemap.map_time(spans_a, t)) for t in points]
        assert values == sorted(values)
        assert values[0] == 0
        assert values[-1] == out_length(middle, ranges_b)


def edit_case_on(source: int) -> st.SearchStrategy[Ranges]:
    """Sorted ranges inside a fixed source length."""
    return edit_case().map(lambda case: [r for r in case[1] if r[2] <= source])


# -- composed maps --------------------------------------------------------------------------------


def _ranges_within(draw: st.DrawFn, source: int) -> Ranges:
    steps = draw(st.lists(st.tuples(st.integers(0, 3000), st.integers(1, 3000), KINDS), max_size=8))
    ranges: Ranges = []
    pos = 0
    for gap, length, kind in steps:
        start, end = pos + gap, pos + gap + length
        if end > source:
            break
        ranges.append((kind, start, end))
        pos = end
    return ranges


@st.composite
def chain_case(draw: st.DrawFn) -> tuple[int, Ranges, Ranges]:
    """Two edits in a row: the second edits the first one's output."""
    source, first = draw(edit_case())
    middle = out_length(source, first)
    assume(middle > 0)
    return source, first, _ranges_within(draw, middle)


class TestComposedMaps:
    @PROPS
    @given(case=chain_case(), extra=st.lists(st.integers(0, 100_000), max_size=10))
    def test_mapping_through_the_composed_map_is_mapping_through_both(self, case, extra) -> None:
        source, first, second = case
        a, b = spans_of(source, first), spans_of(out_length(source, first), second)
        both = timemap.compose(a, b)
        assert_spans_cover(source, both)
        points = interesting_points(a) + [p for p in extra if p <= source]
        for t in points:
            assert timemap.map_time(both, t) == timemap.map_time(b, timemap.map_time(a, t)), t

    @PROPS
    @given(case=chain_case())
    def test_a_composed_map_moves_no_time_only_without_cuts(self, case) -> None:
        source, first, second = case
        middle = out_length(source, first)
        document = timemap.composed([make_map(source, first), make_map(middle, second)])
        assert document["identity"] == all(kind != "cut" for kind, _, _ in [*first, *second])
        TimeMap.model_validate(document)

    def test_a_silence_then_a_cut_of_part_of_it(self) -> None:
        first = make_map(10_000, [("silence", 1000, 3000)])
        second = timemap.for_edit(
            Ids(uuid.UUID(int=4), uuid.UUID(int=3), uuid.UUID(int=5)),
            source_duration_ms=10_000,
            output_duration_ms=9000,
            ranges=[("cut", 2000, 3000)],
        )
        document = timemap.composed([first, second])
        assert [(s["kind"], s["src_start_ms"], s["src_end_ms"], s["out_start_ms"], s["out_end_ms"]) for s in
                document["spans"]] == [
            ("keep", 0, 1000, 0, 1000),
            ("silence", 1000, 2000, 1000, 2000),
            ("cut", 2000, 3000, 2000, 2000),
            ("keep", 3000, 10_000, 2000, 9000),
        ]  # fmt: skip
        assert (document["job_id"], document["source_file_id"], document["output_file_id"]) == (
            str(uuid.UUID(int=4)),
            str(uuid.UUID(int=2)),
            str(uuid.UUID(int=5)),
        )
        assert document["job_ids"] == [str(uuid.UUID(int=1)), str(uuid.UUID(int=4))]
        assert (document["source_duration_ms"], document["output_duration_ms"], document["identity"]) == (
            10_000,
            9000,
            False,
        )

    def test_an_output_a_few_ms_longer_than_the_next_source_stays_audio(self) -> None:
        """Encoder drift: the first step's output is 10 ms longer than the second measured it."""
        first = [{"kind": "keep", "src_start_ms": 0, "src_end_ms": 1010, "out_start_ms": 0, "out_end_ms": 1010}]
        second = timemap.spans_for_ranges(1000, [("cut", 200, 300)])
        both = timemap.compose(first, second)
        assert both[-1] == {"kind": "keep", "src_start_ms": 300, "src_end_ms": 1010, "out_start_ms": 200,
                            "out_end_ms": 910}  # fmt: skip
        assert timemap.map_time(both, 1005) == 905
        silenced = timemap.spans_for_ranges(1000, [("silence", 200, 300)])
        whole = timemap.composed([
            {**make_map(1010, []), "output_duration_ms": 1010},
            {**make_map(1000, [("silence", 200, 300)]), "spans": silenced},
        ])  # fmt: skip
        assert whole["identity"] is True and whole["spans"][-1]["kind"] == "keep"

    def test_an_output_far_longer_than_the_next_source_is_cut_at_its_end(self) -> None:
        first = [{"kind": "keep", "src_start_ms": 0, "src_end_ms": 1200, "out_start_ms": 0, "out_end_ms": 1200}]
        second = timemap.spans_for_ranges(1000, [("cut", 200, 300)])
        both = timemap.compose(first, second)
        assert both[-1] == {"kind": "cut", "src_start_ms": 1000, "src_end_ms": 1200, "out_start_ms": 900,
                            "out_end_ms": 900}  # fmt: skip

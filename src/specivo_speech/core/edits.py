"""Edits: remove parts of a recording by time range. The options, the range rules and
the verification windows, shared by the API (which refuses a bad request with 422) and
the media worker (which runs the stored request). Values only: no tool, no I/O.

An edit takes ranges on the source's timeline, each with an action:

- ``silence`` (the default): the range becomes digital silence; the length is kept.
- ``beep``: the range becomes a tone (``beep.frequency_hz``, ``beep.level_db``); the
  length is kept.
- ``cut``: the range is removed; everything after it moves earlier.

How the ranges are applied (``apply``):

1. Ranges of different actions must not overlap (touching is fine): ``InvalidRanges``.
   Overlapping or touching ranges of the same action are merged. The order of the
   request does not matter.
2. A range that starts at or after the end of the recording is refused
   (``range_out_of_bounds``); one that ends after it is clamped to it (a warning).
3. ``pad_ms`` widens every range on both sides, never past 0 or the end, and never
   into a range of another action: where two padded ranges of different actions would
   overlap, they meet halfway between the ranges as given. Padded ranges of the same
   action that touch are merged.

Fades (``fade_ms``) are put in the kept audio next to an edited range: the audio fades
out before it and back in after it, so the range itself is silent from its first to
its last sample. A beep's tone fades in and out inside its range.

Verification (in ``media.edit``) measures every ``silence`` and ``beep`` range in the
decoded output, leaving out a guard at each edge where a lossy codec spreads the
neighbouring audio (``GUARD_MS``), and for a beep its tone's fades. A range whose
measured window would be shorter than ``MIN_MEASURED_MS`` cannot be verified and is
refused (``range_too_short``).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

from specivo_speech.core import conversions, output_formats
from specivo_speech.core.conversions import Channels, Container, Preset
from specivo_speech.core.output_formats import CUSTOM, CustomFormat

MAX_OPERATIONS = 1000
# The largest transcript (its JSON size) an edit re-times (added in 0.4.0). The worker holds about
# 25 times its size for a moment, which must fit the media container's memory limit. A day of
# speech with word times is about 18 MB.
MAX_RETIME_BYTES = 32 * 1024 * 1024
MAX_PAD_MS = 2000
MAX_FADE_MS = 500
DEFAULT_FADE_MS = 20
MIN_BEEP_HZ = 200
MAX_BEEP_HZ = 4000
DEFAULT_BEEP_HZ = 1000
MIN_BEEP_DB = -60
MAX_BEEP_DB = -6
DEFAULT_BEEP_DB = -18
# Ranges are on a timeline no longer than any deployment accepts.
MAX_MS = conversions.MAX_CLIP_MS

# A silenced range is silent when no sample of its measured window, on any channel,
# peaks above this (dBFS).
SILENCE_MAX_DBFS = -80.0
# A beep's window must hold this share of its energy at the tone's frequency, and its
# level must be within this many dB of the tone's.
BEEP_MIN_TONE_SHARE = 0.9
BEEP_LEVEL_TOLERANCE_DB = 3.0
# A cut output's length: the source's minus the cuts, within this.
CUT_TOLERANCE_MS = 50
# The edge of a range left out of the measurement, by output codec: how far a lossy codec spreads
# the audio next to the range into it. Only the measurement leaves it out: the range itself is
# silenced to its first and last sample. Opus in VoIP mode decays below -80 dBFS within 60 ms, AAC
# reaches two frames far (``output_formats.aac_guard_ms``), FLAC is exact. These are the
# presets'; a custom format has its own (``output_formats.CustomFormat.guard_ms``).
GUARD_MS = {"opus": 60, "aac": output_formats.aac_guard_ms(44_100), "flac": 0}
# The shortest window a lossy output is measured over.
MIN_MEASURED_MS = 10


class Action(StrEnum):
    SILENCE = "silence"
    BEEP = "beep"
    CUT = "cut"


SAME = "same"
OUTPUT_PRESETS = (SAME, *(p.value for p in Preset))
PRESET_MESSAGE = f"One of {', '.join(OUTPUT_PRESETS)}; or a `format` instead of a preset."


@dataclass(frozen=True, order=True)
class Range:
    """A range of the source in whole milliseconds, ``[start_ms, end_ms)``."""

    start_ms: int
    end_ms: int
    action: Action = Action.SILENCE
    # The request's operation it came from, for messages (not compared, not stored).
    operation: int | None = field(default=None, compare=False)
    from_segments: bool = field(default=False, compare=False)  # an operation by transcript segment

    def to_json(self) -> dict[str, Any]:
        return {"action": str(self.action), "start_ms": self.start_ms, "end_ms": self.end_ms}

    @property
    def name(self) -> str | None:
        return f"operations[{self.operation}]" if self.operation is not None else None

    @property
    def length_ms(self) -> int:
        return self.end_ms - self.start_ms


@dataclass(frozen=True)
class SegmentRef:
    """An operation by transcript segment (added in 0.3.0): the ranges of these segments
    of the service's transcript ``transcript_id``, which must be on the edited file's
    timeline. The API resolves them into ranges at submission (``with_ranges``); the
    stored request keeps them under ``segments`` as a record of where the ranges came
    from. ``index``: the operation's position in the request."""

    transcript_id: str
    segment_ids: tuple[int, ...]
    action: Action = Action.SILENCE
    index: int = field(default=0, compare=False)

    def to_json(self) -> dict[str, Any]:
        return {"action": str(self.action), "transcript_id": self.transcript_id, "segment_ids": list(self.segment_ids)}


@dataclass(frozen=True)
class Beep:
    frequency_hz: int = DEFAULT_BEEP_HZ
    level_db: int = DEFAULT_BEEP_DB


@dataclass(frozen=True)
class Output:
    """The output's format as asked: a preset, ``same`` (resolved against the source by
    ``resolve``), or ``custom`` with its ``format`` (added in 0.4.0)."""

    preset: str = SAME
    container: Container | None = None
    channels: Channels | None = None  # None: ``keep``, except ``mono`` for recognition
    format: CustomFormat | None = None

    def to_json(self) -> dict[str, Any]:
        # A worker of an older release does not know ``custom`` and refuses the job.
        return ({"format": self.format.to_json()} if self.format is not None else {}) | {
            "preset": self.preset,
            "container": str(self.container) if self.container else None,
            "channels": str(self.channels) if self.channels else None,
        }


@dataclass(frozen=True)
class EditOptions:
    """An edit as it runs: every default filled in."""

    ranges: tuple[Range, ...]
    pad_ms: int = 0
    fade_ms: int = DEFAULT_FADE_MS
    beep: Beep = field(default_factory=Beep)
    output: Output = field(default_factory=Output)
    stream: int = 0
    delete_source: bool = False
    segments: tuple[SegmentRef, ...] = ()  # operations by transcript segment (added in 0.3.0)
    # The transcript on the source's timeline to carry onto the output's (added in 0.4.0).
    retime_transcript_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        found: dict[str, Any] = {"segments": [ref.to_json() for ref in self.segments]} if self.segments else {}
        if self.retime_transcript_id is not None:
            found["retime_transcript_id"] = self.retime_transcript_id
        return found | {
            "operations": [r.to_json() for r in self.ranges],
            "pad_ms": self.pad_ms,
            "fade_ms": self.fade_ms,
            "beep": {"frequency_hz": self.beep.frequency_hz, "level_db": self.beep.level_db},
            "output": self.output.to_json(),
            "stream": self.stream,
            "delete_source": self.delete_source,
        }


Problems = list[tuple[str, str]]


class InvalidEdit(ValueError):
    """The options break a rule: ``problems`` holds ``(field, message)`` pairs."""

    def __init__(self, problems: Problems) -> None:
        super().__init__("; ".join(f"{name}: {message}" for name, message in problems))
        self.problems = problems


class InvalidRanges(InvalidEdit):
    """The ranges conflict with each other or with the recording."""


# -- parsing --------------------------------------------------------------------------------


def _int(value: object, name: str, bounds: tuple[int, int], problems: Problems) -> int:
    low, high = bounds
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        problems.append((name, f"An integer from {low} to {high}."))
        return low
    return value


def _choice[E: StrEnum](kind: type[E], value: object, name: str, problems: Problems) -> E | None:
    if value is None:
        return None
    try:
        return kind(str(value))
    except ValueError:
        problems.append((name, f"One of {', '.join(v.value for v in kind)}."))
        return None


def _segment_ref(given: Mapping[str, Any], index: int, action: Action, problems: Problems) -> SegmentRef | None:
    name = f"operations[{index}]"
    ids, transcript = given.get("segment_ids"), given.get("transcript_id")
    if given.get("start_ms") is not None or given.get("end_ms") is not None:
        problems.append((name, "Either `start_ms` and `end_ms`, or `segment_ids` with `transcript_id`."))
        return None
    if not isinstance(transcript, str) or not transcript:
        problems.append((f"{name}.transcript_id", "The transcript the segments are of."))
        return None
    if not isinstance(ids, Sequence) or isinstance(ids, str | bytes) or not 1 <= len(ids) <= MAX_OPERATIONS:
        problems.append((f"{name}.segment_ids", f"A list of 1 to {MAX_OPERATIONS} segment ids."))
        return None
    if any(isinstance(i, bool) or not isinstance(i, int) or i < 0 for i in ids):
        problems.append((f"{name}.segment_ids", "Segment ids are integers from 0."))
        return None
    return SegmentRef(transcript, tuple(sorted(set(ids))), action, index)


def _operation(given: object, index: int, problems: Problems) -> Range | SegmentRef | None:
    """A range, or (since 0.3.0) segments of a transcript."""
    name = f"operations[{index}]"
    if not isinstance(given, Mapping):
        problems.append((name, "An object with `start_ms` and `end_ms`, or `segment_ids` and `transcript_id`."))
        return None
    action = _choice(Action, given.get("action") or Action.SILENCE, f"{name}.action", problems) or Action.SILENCE
    if given.get("segment_ids") is not None or given.get("transcript_id") is not None:
        return _segment_ref(given, index, action, problems)
    start = _int(given.get("start_ms"), f"{name}.start_ms", (0, MAX_MS - 1), problems)
    end = _int(given.get("end_ms"), f"{name}.end_ms", (1, MAX_MS), problems)
    if end <= start:
        problems.append((f"{name}.end_ms", "After `start_ms`."))
        return None
    return Range(start, end, action, index)


def _operations(given: object, problems: Problems) -> tuple[tuple[Range, ...], tuple[SegmentRef, ...]]:
    if not isinstance(given, Sequence) or isinstance(given, str | bytes) or not 1 <= len(given) <= MAX_OPERATIONS:
        problems.append(("operations", f"A list of 1 to {MAX_OPERATIONS} ranges."))
        return (), ()
    found = [_operation(item, i, problems) for i, item in enumerate(given)]
    return tuple(r for r in found if isinstance(r, Range)), tuple(r for r in found if isinstance(r, SegmentRef))


def _stored_segments(given: object, problems: Problems) -> tuple[SegmentRef, ...]:
    """A stored request's ``segments``: where its ranges came from (already resolved)."""
    if not given:
        return ()
    if not isinstance(given, Sequence) or isinstance(given, str | bytes):
        problems.append(("segments", "A list of segment operations."))
        return ()
    found = [_operation(item, i, problems) for i, item in enumerate(given)]
    return tuple(r for r in found if isinstance(r, SegmentRef))


def _transcript_id(given: object, problems: Problems) -> str | None:
    if given is None:
        return None
    try:
        return str(uuid.UUID(str(given)))
    except ValueError:
        problems.append(("retime_transcript_id", "A transcript's id."))
        return None


def _output(given: object, problems: Problems) -> Output:
    """``"same"``, a preset name, ``{"preset", "container", "channels"}`` or
    ``{"format", "channels"}``."""
    if given is None or isinstance(given, str):
        given = {"preset": given or SAME}
    if not isinstance(given, Mapping):
        problems.append(("output", "A preset name or an object with `preset`."))
        return Output()
    preset, fmt = _preset_or_format(given, problems)
    container = _choice(Container, given.get("container"), "output.container", problems)
    channels = _choice(Channels, given.get("channels"), "output.channels", problems)
    if container is not None and preset != Preset.PLAYBACK:
        problems.append(("output.container", conversions.CONTAINER_MESSAGE))
    if channels == Channels.KEEP and preset == Preset.RECOGNITION:
        problems.append(("output.channels", "Recognition audio is mono: `mono` or `split`."))
    return Output(preset=preset, container=container, channels=channels, format=fmt)


def _preset_or_format(given: Mapping[str, Any], problems: Problems) -> tuple[str, CustomFormat | None]:
    if given.get("format") is not None:
        if given.get("preset") not in (None, CUSTOM):
            problems.append(("output.format", conversions.ONE_OF_THE_TWO))
        return CUSTOM, output_formats.parse(given["format"], "output.format", problems)
    preset = str(given.get("preset") or SAME)
    if preset not in OUTPUT_PRESETS:
        problems.append(("output.preset", PRESET_MESSAGE))
        preset = SAME
    return preset, None


def parse(given: Mapping[str, Any]) -> EditOptions:
    """The options of a request (``request.edit`` of a job, or the API body as plain
    values) with the defaults filled in; ``InvalidEdit`` lists every problem, and
    ``InvalidRanges`` when only the ranges conflict. Unknown keys are ignored (the API
    refuses them before this)."""
    problems: Problems = []
    ranges, segments = _operations(given.get("operations"), problems)
    segments += _stored_segments(given.get("segments"), problems)
    beep = given.get("beep") or {}
    if not isinstance(beep, Mapping):
        problems.append(("beep", "An object with frequency_hz and level_db."))
        beep = {}
    options = EditOptions(
        ranges=ranges,
        pad_ms=_int(given.get("pad_ms", 0), "pad_ms", (0, MAX_PAD_MS), problems),
        fade_ms=_int(given.get("fade_ms", DEFAULT_FADE_MS), "fade_ms", (0, MAX_FADE_MS), problems),
        beep=Beep(
            frequency_hz=_int(
                beep.get("frequency_hz", DEFAULT_BEEP_HZ), "beep.frequency_hz", (MIN_BEEP_HZ, MAX_BEEP_HZ), problems
            ),
            level_db=_int(beep.get("level_db", DEFAULT_BEEP_DB), "beep.level_db", (MIN_BEEP_DB, MAX_BEEP_DB), problems),
        ),
        output=_output(given.get("output"), problems),
        stream=_int(given.get("stream", 0), "stream", (0, conversions.MAX_STREAM_INDEX), problems),
        delete_source=given.get("delete_source") is True,
        segments=segments,
        retime_transcript_id=_transcript_id(given.get("retime_transcript_id"), problems),
    )
    if problems:
        raise InvalidEdit(problems)
    conflicts = conflicting(options.ranges)
    if conflicts:
        raise InvalidRanges(conflicts)
    return options


def with_ranges(options: EditOptions, resolved: Sequence[tuple[SegmentRef, int, Range]]) -> EditOptions:
    """``options`` with the ranges of its segment operations added (``resolved``: the
    operation, the segment id, its range): ``InvalidEdit`` past ``MAX_OPERATIONS`` ranges
    in all, ``InvalidRanges`` when ranges of different actions overlap (a segment's range
    named ``operations[i].segment_ids``)."""
    ranges = (*options.ranges, *(r for _, _, r in resolved))
    if len(ranges) > MAX_OPERATIONS:
        raise InvalidEdit([("operations", f"At most {MAX_OPERATIONS} ranges, segments included.")])
    names = [r.name or f"operations[{i}]" for i, r in enumerate(options.ranges)]
    names += [f"operations[{ref.index}].segment_ids" for ref, _, _ in resolved]
    conflicts = conflicting(ranges, names)
    if conflicts:
        raise InvalidRanges(conflicts)
    return replace(options, ranges=ranges)


# -- the ranges ---------------------------------------------------------------------------


def conflicting(ranges: Sequence[Range], names: Sequence[str] | None = None) -> Problems:
    """Ranges of different actions that overlap, named by ``names`` (default: their
    index in ``ranges``, ``operations[i]``)."""
    called = list(names) if names is not None else [r.name or f"operations[{i}]" for i, r in enumerate(ranges)]
    order = sorted(range(len(ranges)), key=lambda i: ranges[i])
    problems: Problems = []
    furthest: dict[Action, int] = {}  # per action, the range seen so far that ends last
    for i in order:
        current = ranges[i]
        for action, j in furthest.items():
            if action != current.action and ranges[j].end_ms > current.start_ms:
                problems.append((called[i], f"Overlaps {called[j]} ({ranges[j].action})."))
        j = furthest.get(current.action, -1)
        if j < 0 or ranges[j].end_ms < current.end_ms:
            furthest[current.action] = i
    return problems


def out_of_bounds(ranges: Sequence[Range], duration_ms: int) -> Problems:
    """Ranges that start at or after the end of a recording ``duration_ms`` long."""
    return [
        (
            f"{r.name or f'operations[{i}]'}.{'segment_ids' if r.from_segments else 'start_ms'}",
            f"The recording is {duration_ms} ms long; start before its end.",
        )
        for i, r in enumerate(ranges)
        if r.start_ms >= duration_ms
    ]


def _merge(ranges: Iterable[Range]) -> list[Range]:
    """Sorted ranges with the overlapping or touching ones of the same action merged
    (ranges of different actions never overlap here)."""
    merged: list[Range] = []
    for r in sorted(ranges):
        last = merged[-1] if merged else None
        if last is not None and last.action == r.action and r.start_ms <= last.end_ms:
            merged[-1] = Range(last.start_ms, max(last.end_ms, r.end_ms), r.action)
        else:
            merged.append(r)
    return merged


def _halfway(left: Range, right: Range) -> int:
    return left.end_ms + (right.start_ms - left.end_ms) // 2


def _limits(ranges: Sequence[Range], duration_ms: int) -> list[tuple[int, int]]:
    """How far each range may grow: to halfway to the nearest range of another action
    on each side (the gap after the last range of its own action before it), within
    ``[0, duration_ms]``."""
    count = len(ranges)
    low = [0] * count
    high = [duration_ms] * count
    for i in range(1, count):
        prev, cur = ranges[i - 1], ranges[i]
        low[i] = _halfway(prev, cur) if prev.action != cur.action else low[i - 1]
    for i in range(count - 2, -1, -1):
        cur, nxt = ranges[i], ranges[i + 1]
        high[i] = _halfway(cur, nxt) if cur.action != nxt.action else high[i + 1]
    return list(zip(low, high, strict=True))


@dataclass(frozen=True)
class Applied:
    """The ranges as they run: sorted, merged, padded and clamped."""

    ranges: tuple[Range, ...]
    clamped: int  # ranges that ended after the recording and were clamped


def apply(ranges: Sequence[Range], pad_ms: int, duration_ms: int) -> Applied:
    """The ranges of an edit of a recording ``duration_ms`` long, as the module
    docstring says. ``InvalidRanges`` when ranges of different actions overlap or a
    range starts at or after the end."""
    problems = conflicting(ranges) + out_of_bounds(ranges, duration_ms)
    if problems:
        raise InvalidRanges(problems)
    clamped = sum(1 for r in ranges if r.end_ms > duration_ms)
    given = _merge(Range(r.start_ms, min(r.end_ms, duration_ms), r.action) for r in ranges)
    padded = [
        Range(max(r.start_ms - pad_ms, low), min(r.end_ms + pad_ms, high), r.action)
        for r, (low, high) in zip(given, _limits(given, duration_ms), strict=True)
    ]
    return Applied(ranges=tuple(_merge(padded)), clamped=clamped)


def total_cut_ms(ranges: Iterable[Range]) -> int:
    return sum(r.length_ms for r in ranges if r.action == Action.CUT)


# -- the output -------------------------------------------------------------------------


def resolve(output: Output, codec: str | None, container: str | None) -> conversions.Options:
    """What an edit writes: the preset or the format asked for, or for ``same`` the preset that
    keeps the source's codec: Opus → ``playback`` (WebM from Matroska or WebM, else Ogg), AAC →
    ``playback-aac``, anything else → ``archive`` (lossless FLAC). Channels ``keep``
    unless asked otherwise (recognition audio is mono)."""
    if output.format is not None:
        return conversions.Options(preset=None, format=output.format, channels=output.channels or Channels.KEEP)
    preset_container = output.container
    if output.preset != SAME:
        preset = Preset(output.preset)
    elif codec == "opus":
        preset = Preset.PLAYBACK
        names = (container or "").split(",")
        preset_container = Container.WEBM if {"webm", "matroska"} & set(names) else Container.OGG
    elif codec == "aac":
        preset = Preset.PLAYBACK_AAC
    else:
        preset = Preset.ARCHIVE
    if preset == Preset.PLAYBACK and preset_container is None:
        preset_container = conversions.DEFAULT_CONTAINER
    default = Channels.MONO if preset == Preset.RECOGNITION else Channels.KEEP
    return conversions.Options(preset=preset, container=preset_container, channels=output.channels or default)


def output_codec(chosen: conversions.Options) -> str:
    """The codec of what ``resolve`` answered, as a probe names it."""
    if chosen.format is not None:
        return str(chosen.format.codec)
    return {Preset.PLAYBACK: "opus", Preset.PLAYBACK_AAC: "aac"}.get(chosen.preset or Preset.ARCHIVE, "flac")


def guard_ms(chosen: conversions.Options) -> int:
    """The edge of a range left out of the measurement in what ``resolve`` answered."""
    return chosen.format.guard_ms if chosen.format is not None else GUARD_MS[output_codec(chosen)]


def retimed_files(result: Mapping[str, Any] | None, transcript_id: uuid.UUID | str) -> tuple[uuid.UUID, ...]:
    """The outputs of the edit with this ``result`` when it made the transcript
    ``transcript_id``, else none. They share one timeline, the transcript's; its
    ``source.timeline.file_id`` names the first."""
    if result is None or result.get("retimed_transcript_id") != str(transcript_id):
        return ()
    return tuple(uuid.UUID(str(output)) for output in result.get("output_file_ids") or ())


def tone_fade_ms(r: Range, fade_ms: int) -> int:
    """The fade in and out of a beep's tone, inside its range."""
    return min(fade_ms, r.length_ms // 4)


def measured_window(r: Range, guard_ms: int, fade_ms: int) -> tuple[int, int]:
    """The part of a ``silence`` or ``beep`` range (on the output's timeline) that is
    measured: the range less the codec's guard at each edge, and a beep's tone fades."""
    edge = guard_ms + (tone_fade_ms(r, fade_ms) if r.action == Action.BEEP else 0)
    return r.start_ms + edge, r.end_ms - edge


def too_short(ranges: Iterable[Range], codec: str, fade_ms: int, guard: int | None = None) -> Problems:
    """``silence`` and ``beep`` ranges that cannot be verified in an output of ``codec``:
    their measured window is shorter than ``MIN_MEASURED_MS`` (1 ms for a lossless
    output). ``guard``: the format's (``guard_ms``), by default the codec's in a preset."""
    if guard is None:
        guard = GUARD_MS.get(codec, max(GUARD_MS.values()))
    least = MIN_MEASURED_MS if guard else 1
    problems: Problems = []
    for r in ranges:
        if r.action == Action.CUT:
            continue
        start, end = measured_window(r, guard, fade_ms)
        if end - start < least:
            need = r.length_ms + least - (end - start)
            problems.append(
                (
                    "operations",
                    f"The {r.action} range {r.start_ms}-{r.end_ms} ms is too short to verify in {codec}: "
                    f"at least {need} ms after padding (raise `pad_ms` or choose a lossless output).",
                )
            )
    return problems

"""The timeline of a recording, from its packets' timestamps alone (nothing is decoded).

``read`` lists the packets of one audio stream with ffprobe and ``follow`` applies the rule of
``media.timeline`` to them. The result decides nothing about the audio itself (the filter does,
from the samples), only what must be known beforehand:

- how long the output must be, when the clock went back: the header does not say so;
- whether the input can be opened at a clip's start (``-ss``) or has to be read from its
  beginning, and whether that start lies in a gap;
- that a clip starts after the end.

Reading the packets of six hours of Opus takes a few seconds, less than a third of decoding them,
and no memory to speak of. When the list is past a limit a conversion or an edit is refused
(``media_limit_exceeded``); a transcription goes on without it (``media.prepare``). Added in 0.4.0.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from specivo_speech.core.error_text import safe_error
from specivo_speech.media.formats import FILE_PROBE, FILE_STREAMS
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.probe import MediaInfo, refusal
from specivo_speech.media.runner import INPUT, Tool, ToolCall, ToolFailed, ToolIO, ToolLimits, run_media_tool
from specivo_speech.media.timeline import RESTART, SLACK, Reading, longest_gap

log = logging.getLogger("media.packets")

# Containers whose timestamps are the samples: no gap, no clock.
WITHOUT_TIMESTAMPS = frozenset({"wav", "aiff", "mp3", "flac", "aac", "amr"})

# Containers whose audio may change its sample rate within the file (parts joined end to end).
CHANGING = frozenset({"mpegts", "ogg"})

# About 25 bytes a packet: six hours of Opus in packets of 2.5 ms. Nothing of it is kept.
_LIST_BYTES = 512 * 1024 * 1024
# The gaps kept; a file with more is read from its beginning.
MOST_GAPS = 10_000
_ROUNDING = 0.0015
# Enough to see every stream that starts with the file.
_FIRST_PACKETS = 500
_STATE_THE_END = frozenset({"matroska,webm", "ogg"})

# A clock that went back this often and whose samples add up to the timestamps' range went to
# and fro: there is no gap to fill.
_TO_AND_FRO = 3
# A clip that starts in a gap is read from this long before the gap, and the gap is made this long.
_BEFORE_GAP_MS = 500
_HELD_MS = 1000


@dataclass(frozen=True)
class Timeline:
    """Seconds from the start of the file."""

    start: float  # the first sample
    end: float  # the last one, on the output's clock
    stated_end: float  # the highest timestamp: what a header counts to
    samples: float
    restarts: int = 0
    returns: int = 0  # jumps ahead by just what the clock went back before
    unset_end: float = 0.0  # the last timestamp, had the clock not been set back there
    # A timestamp of the file is a time of the output everywhere.
    plain: bool = True
    # The container may hold audio of another format further on.
    changes: bool = False
    gaps: tuple[tuple[float, float], ...] = field(default=(), repr=False)
    every_gap: bool = True  # False: there are more than ``MOST_GAPS``

    @property
    def spread_ms(self) -> int:
        return round((self.stated_end - self.start) * 1000)

    @property
    def flat(self) -> bool:
        """The clock went to and fro, and the samples alone are the timeline."""
        spread = self.stated_end - self.start
        if self.returns >= _TO_AND_FRO - 1:  # it may have ended before the clock came back
            spread = max(spread, self.unset_end - self.start)
        return self.restarts >= _TO_AND_FRO and abs(self.samples - spread) <= SLACK + 0.005 * spread

    @property
    def unclear(self) -> bool:
        """It went to and fro and left a gap as well: which jump is the gap is not known."""
        return self.returns >= _TO_AND_FRO and not self.flat

    @property
    def length_ms(self) -> int:
        return round((self.samples if self.flat else self.end - self.start) * 1000)

    @property
    def longer_ms(self) -> int:
        """How much longer the output is than the timestamps say."""
        return max(0, self.length_ms - self.spread_ms)

    def part_ms(self, start_ms: int, end_ms: int | None) -> int:
        """How much an output of this part holds. Audio that starts late is not preceded by
        silence."""
        first = round(self.start * 1000)
        last = first + self.length_ms
        return max(0, min(last, last if end_ms is None else end_ms) - max(first, start_ms))

    def gap_at(self, ms: int) -> tuple[float, float] | None:
        at = ms / 1000
        return next((gap for gap in self.gaps if gap[0] <= at < gap[1]), None)

    def lost_a_gap(self, missing_ms: int) -> bool:
        """What an output lacks is just one of the gaps, in a container whose audio can change
        its format there."""
        missing = missing_ms / 1000
        close = not self.every_gap or any(abs(end - start - missing) < 0.25 for start, end in self.gaps)
        return self.changes and missing > 0.5 and close


class Follower:
    """Takes a stream's packets one by one and follows the rule of ``media.timeline``; keeps
    sums, not the packets."""

    def __init__(self, longest: float | None = None) -> None:
        self._longest = longest
        self._moved = self._steps = self._samples = 0.0
        self._first: float | None = None
        self._clock = self._before = self._expected = self._highest = 0.0
        self._back, self._restarts, self._returns = 0.0, 0, 0
        self._behind = 0.0
        self._plain, self._missed = True, False
        self._gaps: list[tuple[float, float]] = []

    def add(self, at: float, secs: float) -> None:
        if self._first is None:
            self._first = self._clock = self._before = self._expected = self._highest = at
        ahead = at - self._expected
        if self._before - at > SLACK:
            self._steps -= ahead
        elif ahead > SLACK:
            self._steps = max(0.0, self._steps - ahead)
            if abs(ahead - self._back) <= SLACK:
                self._returns += 1
                self._behind = 0.0
        if self._steps >= RESTART:
            self._back = self._behind = self._steps
            self._moved, self._steps, self._restarts = self._moved + self._steps, 0.0, self._restarts + 1
        if self._longest is not None and ahead > self._longest:
            self._moved -= ahead
            self._plain = False
        if at + self._moved > self._clock + SLACK:
            self._gap(self._clock, at + self._moved)
            self._clock = at + self._moved
        self._plain = self._plain and abs(self._clock - at) <= SLACK
        self._before, self._expected = at, at + secs
        self._clock += secs
        self._samples += secs
        self._highest = max(self._highest, self._expected)

    def _gap(self, start: float, end: float) -> None:
        if len(self._gaps) < MOST_GAPS:
            self._gaps.append((start, end))
        else:
            self._missed = True

    def timeline(self, *, changes: bool = False) -> Timeline | None:
        """None without packets."""
        if self._first is None:
            return None
        return Timeline(
            start=self._first,
            end=self._clock,
            stated_end=self._highest,
            samples=self._samples,
            restarts=self._restarts,
            returns=self._returns,
            unset_end=self._expected + self._behind,
            plain=self._plain,
            changes=changes,
            gaps=tuple(self._gaps),
            every_gap=not self._missed,
        )


class PacketList:
    """ffprobe's list of packets (``pts_time,duration_time,flags``), read as it arrives.

    Containers round a packet's length (Matroska to 1 ms: 21 for 21.33), which adds up. So the
    length is the step to the next timestamp where the two agree but for that rounding, and where
    none is listed; also where the step is the usual one and the listed length is not (a trimmed MP4
    states the length of a gap at another packet). A packet without a timestamp belongs to the one
    before it. One that an edit list leaves out (flag ``D``) is not in the decoded audio."""

    def __init__(self, zero: float, follower: Follower) -> None:
        """``zero``: what the file's timestamps count from."""
        self._zero, self.follower = zero, follower
        self._rest = b""
        self._at: float | None = None  # the packets not handed on yet: their timestamp,
        self._listed: float | None = 0.0  # listed length (None: not stated)
        self._count = 0  # and number
        self._usual = 0.0  # the length of a packet before

    def feed(self, chunk: bytes) -> None:
        *lines, self._rest = (self._rest + chunk).split(b"\n")
        for line in lines:
            self._row(line)

    def close(self) -> None:
        self._row(self._rest)
        self._hand_on(None)

    def _row(self, line: bytes) -> None:
        at, _, others = line.strip().partition(b",")
        secs, _, flags = others.partition(b",")
        if not at or b"D" in flags:
            return
        stamp, length = _secs(at), _secs(secs)
        if stamp is not None:
            self._hand_on(stamp - self._zero)
            self._at, self._listed, self._count = stamp - self._zero, 0.0, 0
        self._count += 1
        self._listed = self._listed + length if self._listed is not None and length is not None else None

    def _hand_on(self, following: float | None) -> None:
        if self._at is None:
            return
        step = following - self._at if following is not None else None
        secs = self._listed
        if secs is None:
            close = step is not None and 0 < step <= SLACK * self._count
            secs = step if step is not None and close else self._usual * self._count
        elif step is not None:
            rounding = _ROUNDING * self._count
            if abs(step - secs) <= rounding or abs(step - self._usual * self._count) <= rounding:
                secs = step
        self._usual = secs / self._count
        self.follower.add(self._at, secs)


def _secs(text: bytes) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None  # N/A


def read(
    path: Path, info: MediaInfo, stream: int, policy: MediaPolicy, stop: Callable[[], bool] | None = None
) -> Timeline | None:
    """The timeline of an audio stream of ``path`` (probed as ``info``); None when its container
    has no timestamps. ``MediaRefused`` when the list is past a limit or ffprobe cannot read the
    file: without it a wrong length would not be seen."""
    if info.container in WITHOUT_TIMESTAMPS:
        return None
    limits = policy.convert_limits(policy.budget_secs(info, path.stat().st_size, stream), _LIST_BYTES)
    zero = info.start_ms / 1000 if info.start_ms is not None else _zero(path, info, policy, stop)
    listed = PacketList(zero, Follower(longest_gap(info.container)))
    args = ["-select_streams", f"a:{int(stream)}", "-show_entries", "packet=pts_time,duration_time,flags"]
    _list(args, info.has_video, limits, ToolIO(workdir=path.parent, input_path=path, stdout=listed.feed), stop)
    listed.close()
    return listed.follower.timeline(changes=info.container in CHANGING)


def _zero(path: Path, info: MediaInfo, policy: MediaPolicy, stop: Callable[[], bool] | None) -> float:
    """What ffmpeg counts a file's times from, where the headers alone do not tell (a video): the
    lowest timestamp of any stream, among the first packets."""
    args = ["-read_intervals", f"%+#{_FIRST_PACKETS}", "-show_entries", "packet=pts_time,flags"]
    rows = _list(args, info.has_video, policy.probe_limits(), ToolIO(workdir=path.parent, input_path=path), stop)
    found = [_secs(row.split(b",")[0]) for row in rows.splitlines() if b"D" not in row]
    return min((at for at in found if at is not None), default=0.0)


def _list(args: list[str], video: bool, limits: ToolLimits, io: ToolIO, stop: Callable[[], bool] | None) -> bytes:
    # The decoder list would stop ffprobe at a video stream (``media.probe``).
    guard, first = (FILE_STREAMS, ["-nofind_stream_info"]) if video else (FILE_PROBE, [])
    call = ToolCall(Tool.FFPROBE, [*first, *args, "-of", "csv=p=0", "-i", INPUT], guard, limits)
    try:
        return run_media_tool(call, io, stop).stdout
    except ToolFailed as exc:
        if exc.reason == "signal":
            raise
        log.debug("ffprobe did not list a file's packets: %s", safe_error(exc))
        raise refusal(exc) from exc


def corrected(info: MediaInfo, timeline: Timeline | None) -> MediaInfo:
    """``info`` with the length its output has.

    - Matroska and Ogg mostly state where a recording ends, some writers how long it is. That is
      not the same when the first timestamp is late: the one that is nearer to the packets counts.
    - A header does not count what a clock that went back recorded twice, nor the last packets of
      a sender that fell behind."""
    stated = info.duration_ms
    if timeline is None or stated is None or info.duration_estimated or info.has_video:
        return info
    length, till_start = stated, stated - (info.start_ms or 0)
    if info.container in _STATE_THE_END and 0 < till_start < stated:
        length = min((stated, till_start), key=lambda ms: abs(ms - timeline.spread_ms))
    if timeline.longer_ms > SLACK * 1000:
        length = max(length, timeline.length_ms)
    return info.with_duration(length)


def reading(
    info: MediaInfo, timeline: Timeline | None, start_ms: int | None = None, end_ms: int | None = None
) -> Reading:
    """How to read the whole input, or the clip from ``start_ms`` to ``end_ms``.

    Opened at the clip's start, ffmpeg does not see what lies before it. So that is done only
    when the file's timestamps are the output's times; else the input is decoded from its
    beginning, up to the clip's end. A clip that starts in a gap is opened before the gap. An
    ``unclear`` timeline is read without its gaps; only a transcription does that."""
    whole = Reading(info.container, flat=timeline is not None and (timeline.flat or timeline.unclear))
    if start_ms is None and end_ms is None:
        return whole
    start = start_ms or 0
    late = max(0, round(timeline.start * 1000)) if timeline is not None else 0
    clip = replace(whole, start_ms=start, end_ms=end_ms, late_ms=late)
    if timeline is None:
        return replace(clip, seek_ms=start)
    if start == 0 or not timeline.plain or not timeline.every_gap:
        return clip
    gap = timeline.gap_at(start)
    if gap is None:
        return replace(clip, seek_ms=start)
    seek = max(0, int(gap[0] * 1000) - _BEFORE_GAP_MS)
    hold = start - _HELD_MS
    return replace(clip, seek_ms=seek, hold_ms=hold if hold > seek else None)

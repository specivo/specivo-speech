"""The timeline of a recording, from its packets' timestamps alone (nothing is decoded).

``read`` lists the packets of one audio stream with ffprobe and ``follow`` applies the rule of
``media.timeline`` to them. The result decides nothing about the audio itself (the filter does,
from the samples), only what must be known beforehand:

- how long the output must be, when the clock went back: the header does not say so;
- whether the input can be opened at a clip's start (``-ss``) or has to be read from its
  beginning, and whether that start lies in a gap;
- that a clip starts after the end.

Reading the packets of six hours of Opus takes two to three seconds, a fifth of decoding them.
Where the list cannot be read (a limit, a codec without packet lengths) nothing is known:
a clip is then read from the beginning. Added in 0.4.0.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

from specivo_speech.core.error_text import safe_error
from specivo_speech.media.formats import FILE_PROBE, FILE_STREAMS
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.probe import AudioStream, MediaInfo
from specivo_speech.media.runner import INPUT, Tool, ToolCall, ToolFailed, ToolIO, run_media_tool
from specivo_speech.media.timeline import RESTART, SLACK, Reading, longest_gap

log = logging.getLogger("media.packets")

# Containers whose timestamps are the samples: no gap, no clock.
WITHOUT_TIMESTAMPS = frozenset({"wav", "aiff", "mp3", "flac", "aac", "amr"})

# Containers whose audio may change its sample rate within the file (parts joined end to end).
CHANGING = frozenset({"mpegts", "ogg"})

# About 20 bytes a packet: six hours of Opus in packets of 10 ms.
_LIST_BYTES = 64 * 1024 * 1024
# Samples of a packet, for containers that do not state its length.
_SAMPLES = {"aac": 1024, "mp3": 1152, "ac3": 1536, "eac3": 1536, "mp2": 1152}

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
    # A timestamp of the file is a time of the output everywhere.
    plain: bool = True
    # The container may hold audio of another format further on.
    changes: bool = False
    gaps: tuple[tuple[float, float], ...] = field(default=(), repr=False)

    @property
    def flat(self) -> bool:
        """The clock went to and fro, and the samples alone are the timeline."""
        spread = self.stated_end - self.start
        return self.restarts >= _TO_AND_FRO and abs(self.samples - spread) <= SLACK + 0.005 * spread

    @property
    def length_ms(self) -> int:
        return round((self.samples if self.flat else self.end - self.start) * 1000)

    @property
    def longer_ms(self) -> int:
        """How much longer the output is than the timestamps say."""
        return max(0, self.length_ms - round((self.stated_end - self.start) * 1000))

    def gap_at(self, ms: int) -> tuple[float, float] | None:
        at = ms / 1000
        return next((gap for gap in self.gaps if gap[0] <= at < gap[1]), None)

    def lost_a_gap(self, missing_ms: int) -> bool:
        """What an output lacks is just one of the gaps, in a container whose audio can change
        its format there."""
        missing = missing_ms / 1000
        close = any(abs(end - start - missing) < 0.25 for start, end in self.gaps)
        return self.changes and missing > 0.5 and close


def follow(packets: Iterable[tuple[float, float]], longest: float | None = None) -> Timeline | None:
    """The timeline of ``(timestamp, length)`` pairs in seconds, as ``media.timeline`` writes
    it; None without packets."""
    moved = steps = samples = 0.0
    first = clock = before = expected = highest = 0.0
    restarts, plain, gaps, empty = 0, True, [], True
    for at, secs in packets:
        if empty:
            first = clock = before = expected = highest = at
            empty = False
        if before - at > SLACK:
            steps += expected - at
        elif at - expected > SLACK:
            steps = max(0.0, steps - (at - expected))
        if steps >= RESTART:
            moved, steps, restarts = moved + steps, 0.0, restarts + 1
        if longest is not None and at - expected > longest:
            moved -= at - expected
            plain = False
        if at + moved > clock + SLACK:
            gaps.append((clock, at + moved))
            clock = at + moved
        plain = plain and abs(clock - at) <= SLACK
        before, expected = at, at + secs
        clock += secs
        samples += secs
        highest = max(highest, expected)
    if empty:
        return None
    return Timeline(first, clock, highest, samples, restarts, plain, gaps=tuple(gaps))


def _rows(listed: bytes, usual: float | None) -> Iterator[tuple[float, float]]:
    """The packets of ffprobe's list; ``ValueError`` for one of unknown length."""
    for line in listed.splitlines():
        at, _, secs = line.strip().rstrip(b",").partition(b",")
        if not at or at == b"N/A":
            continue
        if secs and secs != b"N/A":
            yield float(at), float(secs)
        elif usual is not None:
            yield float(at), usual
        else:
            raise ValueError("a packet of unknown length")


def _usual_secs(stream: AudioStream) -> float | None:
    samples = _SAMPLES.get(stream.codec or "")
    return samples / stream.sample_rate if samples and stream.sample_rate else None


def read(
    path: Path, info: MediaInfo, stream: int, policy: MediaPolicy, stop: Callable[[], bool] | None = None
) -> Timeline | None:
    """The timeline of an audio stream of ``path`` (probed as ``info``); None when its container
    has no timestamps, or when they could not be read."""
    if info.container in WITHOUT_TIMESTAMPS:
        return None
    # The decoder list would stop ffprobe at a video stream (``media.probe``).
    guard, first = (FILE_STREAMS, ["-nofind_stream_info"]) if info.has_video else (FILE_PROBE, [])
    args = [*first, "-select_streams", f"a:{int(stream)}", "-show_entries", "packet=pts_time,duration_time"]
    limits = replace(policy.probe_limits(), output_bytes=_LIST_BYTES)
    call = ToolCall(Tool.FFPROBE, [*args, "-of", "csv=p=0", "-i", INPUT], guard, limits)
    try:
        listed = run_media_tool(call, ToolIO(workdir=path.parent, input_path=path), stop).stdout
        rows = _rows(listed, _usual_secs(info.audio[stream]))
        zero = info.start_ms / 1000
        found = follow(((at - zero, secs) for at, secs in rows), longest_gap(info.container))
        return replace(found, changes=info.container in CHANGING) if found else None
    except ToolFailed as exc:
        if exc.reason == "signal":
            raise
        log.debug("ffprobe did not list a file's packets: %s", safe_error(exc))
    except ValueError as exc:
        log.debug("A file's packets have no timeline: %s", safe_error(exc))
    return None


def corrected(info: MediaInfo, timeline: Timeline | None) -> MediaInfo:
    """``info`` with the length its output has: a header does not count what a clock that went
    back recorded twice, nor the last packets of a sender that fell behind."""
    stated = info.duration_ms is not None and not info.duration_estimated and not info.has_video
    if timeline is None or not stated or timeline.longer_ms <= SLACK * 1000:
        return info
    return info.with_duration(max(info.duration_ms or 0, timeline.length_ms))


def reading(
    info: MediaInfo, timeline: Timeline | None, start_ms: int | None = None, end_ms: int | None = None
) -> Reading:
    """How to read the whole input, or the clip from ``start_ms`` to ``end_ms``.

    Opened at the clip's start, ffmpeg does not see what lies before it. So that is done only
    when the file's timestamps are the output's times; else the input is decoded from its
    beginning, up to the clip's end. A clip that starts in a gap is opened before the gap."""
    whole = Reading(info.container, flat=timeline is not None and timeline.flat)
    if start_ms is None and end_ms is None:
        return whole
    start = start_ms or 0
    clip = replace(whole, start_ms=start, end_ms=end_ms)
    if start == 0 or (timeline is None and info.container not in WITHOUT_TIMESTAMPS):
        return clip
    if timeline is None:
        return replace(clip, seek_ms=start)
    if not timeline.plain:
        return clip
    gap = timeline.gap_at(start)
    if gap is None:
        return replace(clip, seek_ms=start)
    seek = max(0, int(gap[0] * 1000) - _BEFORE_GAP_MS)
    hold = start - _HELD_MS
    return replace(clip, seek_ms=seek, hold_ms=hold if hold > seek else None)

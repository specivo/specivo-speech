"""The samples of an edit: applying the ranges to raw PCM, and measuring the result.

An edit decodes its source once to raw interleaved PCM (``media.edit``), changes that
file in place here, and encodes it. The change is exact to the sample, with no filter
graph and nothing from the request in any command:

- ``silence``: the range's samples become 0.
- ``beep``: the range's samples become a sine tone at ``frequency_hz`` peaking at
  ``level_db`` dBFS on every channel, faded in and out inside the range.
- ``cut``: the range's samples are dropped; the audio after it moves earlier (in
  place, the file is shortened at the end).
- Fades: kept audio next to an edited range fades out before it and in after it
  (linear, ``fade_ms``, at most half of the kept stretch), so the range itself is
  edited from its first sample to its last.

``measure`` reads a decoded output back: the peak of each silenced window and how
much of each beep window is the tone, per channel. The PCM is read through a memory
map, a chunk at a time where it is written. Sample positions are whole milliseconds
rounded to the nearest sample.
"""

from __future__ import annotations

import math
import os
import stat
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from specivo_speech.core.edits import Action, Beep, Range
from specivo_speech.media.runner import ToolStopped, UnsafeInvocation

# Frames changed or moved per step (a stop request is checked between steps).
_CHUNK_FRAMES = 1 << 18


@dataclass(frozen=True)
class Layout:
    """Raw interleaved PCM: little-endian signed integers of ``width`` bytes."""

    sample_rate: int
    channels: int
    width: int  # 2 (s16le) or 4 (s32le)

    @property
    def dtype(self) -> np.dtype:
        return np.dtype("<i2" if self.width == 2 else "<i4")

    @property
    def full_scale(self) -> int:
        return (1 << (8 * self.width - 1)) - 1

    @property
    def frame_bytes(self) -> int:
        return self.channels * self.width

    @property
    def ffmpeg_format(self) -> str:
        return "s16le" if self.width == 2 else "s32le"

    def frame(self, ms: int) -> int:
        """The sample at ``ms`` milliseconds."""
        return (ms * self.sample_rate + 500) // 1000

    def ms(self, frames: int) -> int:
        """Whole milliseconds of ``frames`` samples."""
        return frames * 1000 // self.sample_rate


def adopt(path: Path, max_bytes: int, *, write: bool) -> int:
    """Open a PCM file a tool wrote, after the tool and everything it started are gone:
    without following a link, a regular file with one link, at most ``max_bytes``.
    Returns the descriptor. ``UnsafeInvocation`` otherwise."""
    flags = (os.O_RDWR if write else os.O_RDONLY) | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise UnsafeInvocation("the decoded audio cannot be opened as a file") from exc
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > max_bytes:
        os.close(fd)
        raise UnsafeInvocation("the decoded audio is not a regular file of the allowed size")
    return fd


def _frames(fd: int, layout: Layout) -> int:
    return os.fstat(fd).st_size // layout.frame_bytes


def _map(fd: int, layout: Layout, frames: int, *, write: bool) -> np.memmap:
    with os.fdopen(os.dup(fd), "r+b" if write else "rb") as handle:
        return np.memmap(handle, dtype=layout.dtype, mode="r+" if write else "r", shape=(frames, layout.channels))


# -- applying an edit --------------------------------------------------------------------


@dataclass(frozen=True)
class Segment:
    """A stretch of the source in samples: ``keep`` or an action."""

    kind: str
    start: int
    end: int


def segments(ranges: Sequence[Range], layout: Layout, frames: int) -> list[Segment]:
    """The source cut into kept stretches and the applied ranges (sorted, apart or
    touching, inside the source). A range that ends at the source's last whole
    millisecond takes the samples after it too."""
    found: list[Segment] = []
    at = 0
    last_ms = layout.ms(frames)
    for r in ranges:
        start = min(layout.frame(r.start_ms), frames)
        end = frames if r.end_ms >= last_ms else min(layout.frame(r.end_ms), frames)
        if start > at:
            found.append(Segment("keep", at, start))
        if end > start:
            found.append(Segment(str(r.action), start, end))
        at = max(at, end)
    if at < frames:
        found.append(Segment("keep", at, frames))
    return found


def _stops(stop: Callable[[], bool] | None) -> None:
    if stop is not None and stop():
        raise ToolStopped("stopped while editing")


def _steps(start: int, end: int) -> Iterator[tuple[int, int]]:
    for at in range(start, end, _CHUNK_FRAMES):
        yield at, min(at + _CHUNK_FRAMES, end)


def _ramp(count: int, *, rising: bool) -> np.ndarray:
    """Linear gains over ``count`` samples: 0 up to just below 1, or the reverse."""
    gains = np.arange(count, dtype=np.float64) / count
    return gains if rising else gains[::-1]


def _scale(audio: np.memmap, start: int, gains: np.ndarray, layout: Layout) -> None:
    end = start + len(gains)
    scaled = np.rint(audio[start:end].astype(np.float64) * gains[:, None])
    audio[start:end] = scaled.astype(layout.dtype)


def _fade_keep(audio: np.memmap, seg: Segment, edges: tuple[bool, bool], fade: int, layout: Layout) -> None:
    """Fade a kept stretch in at its start and out at its end, where an edit borders it."""
    length = min(fade, (seg.end - seg.start) // 2)
    if length <= 0:
        return
    if edges[0]:
        _scale(audio, seg.start, _ramp(length, rising=True), layout)
    if edges[1]:
        _scale(audio, seg.end - length, _ramp(length, rising=False), layout)


def _tone(
    audio: np.memmap, seg: Segment, effect: tuple[Beep, int], layout: Layout, stop: Callable[[], bool] | None
) -> None:
    beep, fade = effect
    amplitude = layout.full_scale * 10 ** (beep.level_db / 20)
    step = 2 * math.pi * beep.frequency_hz / layout.sample_rate
    length = seg.end - seg.start
    ramp = min(fade, length // 4)
    for start, end in _steps(seg.start, seg.end):
        _stops(stop)
        index = np.arange(start - seg.start, end - seg.start, dtype=np.float64)
        wave = amplitude * np.sin(step * index)
        if ramp:
            wave *= np.clip(np.minimum(index, length - 1 - index) / ramp, 0.0, 1.0)
        audio[start:end] = np.rint(wave).astype(layout.dtype)[:, None]


def _silence(audio: np.memmap, seg: Segment, stop: Callable[[], bool] | None) -> None:
    for start, end in _steps(seg.start, seg.end):
        _stops(stop)
        audio[start:end] = 0


def _compact(audio: np.memmap, kept: Sequence[Segment], stop: Callable[[], bool] | None) -> int:
    """Move every stretch that stays to the front, in order; returns the frames kept."""
    write = 0
    for seg in kept:
        if seg.start == write:
            write = seg.end
            continue
        for start, end in _steps(seg.start, seg.end):
            _stops(stop)
            audio[write : write + end - start] = audio[start:end]
            write += end - start
    return write


@dataclass(frozen=True)
class Rendered:
    frames_in: int
    frames_out: int


def render(
    fd: int, layout: Layout, ranges: Sequence[Range], effect: tuple[Beep, int], stop: Callable[[], bool] | None = None
) -> Rendered:
    """Apply ``ranges`` to the PCM open on ``fd`` (``adopt(write=True)``) in place, and
    shorten it to what is left. ``effect``: the beep's tone and the fade in
    milliseconds."""
    beep, fade_ms = effect
    frames = _frames(fd, layout)
    if frames == 0:
        return Rendered(0, 0)
    fade = layout.frame(fade_ms)
    found = segments(ranges, layout, frames)
    audio = _map(fd, layout, frames, write=True)
    for i, seg in enumerate(found):
        _stops(stop)
        if seg.kind == "keep":
            edited = (i > 0, i < len(found) - 1)  # every neighbour of a kept stretch is an edit
            _fade_keep(audio, seg, edited, fade, layout)
        elif seg.kind == Action.SILENCE:
            _silence(audio, seg, stop)
        elif seg.kind == Action.BEEP:
            _tone(audio, seg, (beep, fade), layout, stop)
    kept = _compact(audio, [s for s in found if s.kind != Action.CUT], stop)
    audio.flush()
    del audio
    os.ftruncate(fd, kept * layout.frame_bytes)
    return Rendered(frames, kept)


# -- measuring the output -------------------------------------------------------------------


@dataclass(frozen=True)
class Window:
    """A stretch of the output to measure, in milliseconds of the output."""

    action: Action
    start_ms: int
    end_ms: int


@dataclass
class Measured:
    """What the decoded output holds in the measured windows."""

    frames: int
    silence_peak: int = 0  # the largest absolute sample in any silenced window
    beep_worst_share: float | None = None  # the smallest share of a beep window's energy in the tone
    beep_worst_level_db: float | None = None  # the level furthest from the tone's, as a difference in dB
    failed: list[str] | None = None

    def fail(self, why: str) -> None:
        self.failed = [*(self.failed or []), why]


def _peak(audio: np.memmap, start: int, end: int, stop: Callable[[], bool] | None) -> int:
    peak = 0
    for a, b in _steps(start, end):
        _stops(stop)
        chunk = audio[a:b]
        if chunk.size:
            peak = max(peak, int(np.abs(chunk.astype(np.int64)).max()))
    return peak


def _tone_share(signal: np.ndarray, frequency_hz: int, sample_rate: int) -> tuple[float, float]:
    """The share of ``signal``'s energy at ``frequency_hz``, and its RMS."""
    energy = float(np.dot(signal, signal))
    if energy <= 0:
        return 0.0, 0.0
    phase = 2 * math.pi * frequency_hz / sample_rate * np.arange(len(signal))
    sine, cosine = float(np.dot(signal, np.sin(phase))), float(np.dot(signal, np.cos(phase)))
    return (sine * sine + cosine * cosine) * 2 / len(signal) / energy, math.sqrt(energy / len(signal))


# A beep is measured over at most this long a stretch at its middle.
_BEEP_MEASURE_MS = 1000


def _measure_beep(audio: np.memmap, window: Window, beep: Beep, layout: Layout, result: Measured) -> None:
    middle = (window.start_ms + window.end_ms) // 2
    half = min(window.end_ms - window.start_ms, _BEEP_MEASURE_MS) // 2
    start, end = layout.frame(middle - half), layout.frame(middle + half)
    expected_rms = layout.full_scale * 10 ** (beep.level_db / 20) / math.sqrt(2)
    for channel in range(layout.channels):
        signal = audio[start:end, channel].astype(np.float64)
        if not len(signal):
            continue
        share, rms = _tone_share(signal, beep.frequency_hz, layout.sample_rate)
        off_db = abs(20 * math.log10(rms / expected_rms)) if rms > 0 else math.inf
        result.beep_worst_share = share if result.beep_worst_share is None else min(result.beep_worst_share, share)
        worst = result.beep_worst_level_db
        result.beep_worst_level_db = off_db if worst is None else max(worst, off_db)


def measure(
    fd: int, layout: Layout, windows: Sequence[Window], beep: Beep, stop: Callable[[], bool] | None = None
) -> Measured:
    """Read the decoded output open on ``fd``: its length, and every window's content."""
    frames = _frames(fd, layout)
    result = Measured(frames=frames)
    if frames == 0:
        return result
    audio = _map(fd, layout, frames, write=False)
    for window in windows:
        start, end = layout.frame(window.start_ms), layout.frame(window.end_ms)
        if end > frames:
            result.fail(f"{window.action} window {window.start_ms}-{window.end_ms} ms is past the output's end")
            continue
        if window.action == Action.SILENCE:
            result.silence_peak = max(result.silence_peak, _peak(audio, start, end, stop))
        else:
            _stops(stop)
            _measure_beep(audio, window, beep, layout, result)
    del audio
    return result

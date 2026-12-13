"""Where a recording's time 0 is: the moment a player shows as 0, and how much later its audio
starts.

Screen and camera recordings often have audio that starts after the picture. A player counts from
the first thing it plays, so every output (``media.timeline``) has that offset as silence at its
start. ``measured`` finds it, and leaves it in ``MediaInfo.start``, the one place to read it.

- **Time 0** is the lowest first presentation time of the streams a player plays: every audio
  stream and every real video stream. A cover picture, thumbnails, subtitles, data and timecode
  tracks do not count.
- **The offset** is the first presented sample of the chosen audio stream less that. An encoder's
  priming that the container marks (an MP4 edit list, the codec delay of WebM, "skip samples") is
  not presented. Priming it does not mark (AAC or MP3 in MPEG-TS and AVI) is audio like any other.
- A file with one stream has none, nor has audio that starts first. Of several audio streams
  without a video, one that starts later than another has: the streams of a file share a clock.
- Up to ``ROUNDING_MS`` is a container's rounding, and no offset.

The header does not tell for WebM, Matroska and MPEG-TS, so ffprobe lists the first ``_HEAD``
packets, and for a stream that is not among them its own first ones. Video packets come in decoding
order, so the lowest time of the first ``_REORDERED`` counts. Nothing is decoded but the first
``_FRAMES`` frames of the audio: damaged packets give no sound (``Start.first``), so audio whose
first ones are starts late as well. A stream whose packets have no time at all is refused
(``media_check_failed``): its audio would be put at a wrong one. Added in 0.4.0.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from typing import Any

from specivo_speech.core.errors import MediaRefused
from specivo_speech.media.formats import AUDIO_DECODERS, FILE_DECODE, WITHOUT_TIMESTAMPS
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.probe import MediaInfo, Start, refusal, show
from specivo_speech.media.runner import INPUT, Arg, Tool, ToolCall, ToolFailed, ToolIO, ToolLimits, run_media_tool
from specivo_speech.media.timeline import SLACK

ROUNDING_MS = 2

# Enough to see every stream that starts with the file.
_HEAD = 500
# The first packets of one stream: some of MPEG-TS have no time of their own.
_OWN = 64
# More packets than one that is shown first can come after in decoding order (16 in H.264 and H.265).
_REORDERED = 17
# About 250 bytes a packet.
_LIST_BYTES = 1024 * 1024
_SHOWN = (
    "packet=stream_index,pts_time,dts_time,size,flags:packet_side_data=skip_samples"
    ":stream=index,codec_type,sample_rate:stream_disposition=attached_pic,timed_thumbnails"
)
# The first frames that decode, however many packets before them are damaged.
_FRAMES = 1000
_FIRST_FRAMES = ("-vn", "-sn", "-dn", "-c:a", "pcm_s16le", "-f", "framecrc", "-")
_FRAMES_BYTES = 256 * 1024
# A line that an audio decoder wrote, or ffmpeg about one: they say nothing of a whole recording, and
# what they say of a damaged one is in no list. The picture's decoder, which is not allowed, is another.
_COMPLAINT = re.compile(rf"^\[(?:{'|'.join(AUDIO_DECODERS)}) @ |\[dec:(?:{'|'.join(AUDIO_DECODERS)}) @ ", re.MULTILINE)
# The timestamps are right again after damaged packets when they keep step for so long, in seconds.
_IN_STEP = 1.0
_STEP_OFF = 0.005


@dataclass
class _Stream:
    """A stream a player plays, and the presentation times of its first packets."""

    index: int
    audio: bool
    rate: int
    times: list[float] = field(default_factory=list)
    packets: int = 0

    def add(self, row: dict[str, Any]) -> None:
        if "D" in str(row.get("flags")) or str(row.get("size")) == "0":
            return  # left out by an edit list, or a place holder
        self.packets += 1
        at = _time(row)
        if at is not None:
            self.times.append(at + (self._skipped(row) if self.audio else 0.0))

    def _skipped(self, row: dict[str, Any]) -> float:
        marked = [side.get("skip_samples") for side in row.get("side_data_list") or []]
        samples = next((int(count) for count in marked if count is not None), 0)
        return samples / self.rate if self.rate else 0.0

    @property
    def settled(self) -> bool:
        return len(self.times) >= (1 if self.audio else _REORDERED)

    @property
    def first(self) -> float:
        return self.times[0] if self.audio else min(self.times[:_REORDERED])


def _seconds(value: object) -> float | None:
    try:
        secs = float(str(value))
    except ValueError:
        return None  # N/A
    return secs if math.isfinite(secs) else None


def _time(row: dict[str, Any]) -> float | None:
    """AVI gives a decoding time only where frames are reordered."""
    shown = _seconds(row.get("pts_time"))
    return shown if shown is not None else _seconds(row.get("dts_time"))


def _played(stream: dict[str, Any]) -> bool:
    disposition = stream.get("disposition") or {}
    picture = disposition.get("attached_pic") or disposition.get("timed_thumbnails")
    return stream.get("codec_type") == "audio" or (stream.get("codec_type") == "video" and not picture)


@dataclass(frozen=True)
class Frame:
    at: float
    secs: float
    graph: bool  # ffmpeg built its filter graph for it


@dataclass(frozen=True)
class SourceFile:
    path: Path
    info: MediaInfo
    stop: Callable[[], bool] | None

    def packets(self, args: list[str], limits: ToolLimits) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The packets ffprobe lists for ``args``, and the file's streams."""
        io = ToolIO(workdir=self.path.parent, input_path=self.path)
        found = show(self.info, [*args, "-show_entries", _SHOWN, "-of", "json"], limits, io, self.stop)
        try:
            data = json.loads(found)
            return list(data.get("packets") or []), list(data["streams"])
        except (ValueError, KeyError, TypeError) as exc:
            raise MediaRefused("unsupported_input", "packet list unreadable") from exc

    def first_frames(
        self, stream: int, limits: ToolLimits, opened: tuple[str, ...] = ("-copyts",), count: int = _FRAMES
    ) -> tuple[list[Frame], bool]:
        """The first frames of an audio stream that decode when the file is ``opened`` with these
        options, and whether some of its packets do not."""
        args: list[Arg] = ["-threads", "1", "-max_error_rate", "1", *opened, "-i", INPUT, "-map", f"0:a:{stream}"]
        # Timestamps are doubled, so that the last bit tells the first frame of every filter graph.
        rate = self.info.audio[stream].sample_rate or 48_000
        marks = ["-ar", str(rate), "-af", f"aresample=osr={rate}:osf=s16,asetpts='2*PTS+not(N)'"]
        io = ToolIO(workdir=self.path.parent, input_path=self.path)
        call = ToolCall(Tool.FFMPEG, [*args, *marks, "-frames:a", str(count), *_FIRST_FRAMES], FILE_DECODE, limits)
        try:
            shown = run_media_tool(call, io, self.stop)
        except ToolFailed as exc:
            if exc.reason == "signal":
                raise
            raise refusal(exc) from exc
        found = []
        for line in shown.stdout.decode(errors="replace").splitlines():
            if line and not line.startswith("#"):
                _, _, at, length, *_ = line.split(",")  # stream, dts, pts, duration, size, checksum
                found.append(Frame((int(at) >> 1) / rate, int(length) / rate, int(at) & 1 == 1))
        odd = self.info.audio[stream].codec == "opus" and _of_odd_length(found)
        return found, odd or _COMPLAINT.search(shown.stderr) is not None


def _of_odd_length(frames: list[Frame]) -> bool:
    """An Opus packet states its own length, so most random bytes are a valid one, of another length
    than the recording's, and the timestamps contradict it: the next one, or in MPEG-TS, which has one
    for several packets, one soon after. A frame of the usual length that does not meet the next is
    only late, and one of another length that does is how it was encoded."""
    usual = Counter(round(frame.secs, 4) for frame in frames).most_common(1)
    odd = -math.inf
    for one, after in pairwise(frames):
        if round(one.secs, 4) != usual[0][0]:
            odd = one.at
        if abs(after.at - one.at - one.secs) > _STEP_OFF and after.at - odd < _IN_STEP:
            return True
    return False


def _behind(frames: list[Frame]) -> tuple[float, float]:
    """How far the audio is behind its timestamps once they keep step, and from when they do. A
    damaged packet leaves a hole that is too short to be a gap (``media.timeline``), gives more sound
    than it stands for, or changes the format just before a hole: what follows would be at a wrong
    time for good. A clip that starts between them is read from the beginning as well: opened there,
    it would not know of the hole it starts in."""
    clock = since = frames[0].at
    behind = moved = 0.0
    for frame in frames:
        if frame.graph:
            moved = clock - frame.at  # it counts on from the audio before it
        if frame.at + moved > clock + SLACK:
            clock, since = frame.at + moved, frame.at
        if abs(frame.at - clock - behind) > _STEP_OFF:
            behind, since = frame.at - clock, frame.at
        clock += frame.secs
        if frame.at + frame.secs - since >= _IN_STEP:
            return behind if abs(behind) > _STEP_OFF else 0.0, since
    return 0.0, 0.0


def _find(file: SourceFile, policy: MediaPolicy, stream: int) -> tuple[list[_Stream], float, float]:
    """The streams a player plays with the times of their first packets, the lowest timestamp of
    any stream, and that of the other streams."""
    head, shown = file.packets(["-read_intervals", f"%+#{_HEAD}"], policy.probe_limits())
    played = [
        _Stream(int(s["index"]), s.get("codec_type") == "audio", int(_seconds(s.get("sample_rate")) or 0))
        for s in shown
        if _played(s)
    ]
    for one in played:
        for row in head:
            if row.get("stream_index") == one.index:
                one.add(row)
    indexes = {one.index for one in played}
    stamps = [
        (at, row.get("stream_index") in indexes)
        for row in head
        if "D" not in str(row.get("flags")) and (at := _seconds(row.get("pts_time"))) is not None
    ]
    lowest = min((at for at, _ in stamps), default=0.0)
    others = min((at for at, plays in stamps if not plays), default=math.inf)
    if len(head) < _HEAD:
        return played, lowest, others  # that was all of the file
    # Further on in the file, which is read as far as that: the time for reading all of it.
    secs = policy.budget_secs(file.info, file.path.stat().st_size, stream)
    for at, one in enumerate(played):
        if not one.settled:
            args = ["-select_streams", str(one.index), "-read_intervals", f"%+#{_OWN}"]
            own = replace(one, times=[], packets=0)
            for row in file.packets(args, policy.convert_limits(secs, _LIST_BYTES))[0]:
                own.add(row)
            played[at] = own
    return played, lowest, others


def measured(
    path: Path, info: MediaInfo, stream: int, policy: MediaPolicy, stop: Callable[[], bool] | None = None
) -> MediaInfo:
    """``info`` with the ``start`` of its audio stream ``stream``. ``MediaRefused`` when the times
    of a stream cannot be read."""
    alone = info.stream_count == 1 and info.start_ms is not None
    if alone or info.container in WITHOUT_TIMESTAMPS:
        return info
    file = SourceFile(path, info, stop)
    played, lowest, others = _find(file, policy, stream)
    if any(one.packets and not one.times for one in played):
        raise MediaRefused("media_check_failed", "a stream's packets have no times")
    audio = [one for one in played if one.audio]
    if stream >= len(audio) or not audio[stream].times:
        return replace(info, start=Start(zero=lowest, lowest=lowest))  # no audio: the run says so
    chosen = audio[stream]
    zero = min(one.first for one in played if one.times)
    offset = round((chosen.first - zero) * 1000)
    late = offset > ROUNDING_MS
    counts = late or (zero - others) * 1000 > ROUNDING_MS
    plain = Start(zero, lowest, offset if late else 0, first=chosen.first, counts=counts)
    limits = policy.convert_limits(policy.budget_secs(info, path.stat().st_size, stream), _FRAMES_BYTES)
    frames, damaged = file.first_frames(stream, limits)
    return replace(info, start=_with_sound(plain, offset, frames, damaged))


def _with_sound(plain: Start, offset: int, frames: list[Frame], damaged: bool) -> Start:
    """``plain``, the start by the packets, with the first frame that decodes. Damaged packets give
    no sound, and a codec's first one may give none: the silence lasts until there is some. The
    runs know their first frame by its timestamp."""
    if not frames or not (plain.offset_ms or damaged):
        return plain  # without a frame the run says so
    first, (behind, settled) = frames[0].at, _behind(frames)
    if damaged:
        offset = max(offset, round((first + behind - plain.zero) * 1000))
    else:
        behind = max(behind, min(0.0, plain.zero - first))  # no sound is cut off
        settled = settled if behind else 0.0
    offset = offset if offset > ROUNDING_MS else 0
    return replace(plain, offset_ms=offset, first=first, behind=behind, settled=settled, counts=True, damaged=damaged)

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

Nothing is decoded: the header does not tell for WebM, Matroska and MPEG-TS, so ffprobe lists the
first ``_HEAD`` packets, and for a stream that is not among them its own first ones. Video packets
come in decoding order, so the lowest time of the first ``_REORDERED`` counts. A stream whose
packets have no time at all is refused (``media_check_failed``): its audio would be put at a wrong
one. Added in 0.4.0.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from specivo_speech.core.errors import MediaRefused
from specivo_speech.media.formats import WITHOUT_TIMESTAMPS
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.probe import MediaInfo, Start, show
from specivo_speech.media.runner import ToolIO, ToolLimits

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
# Codecs that may change their sample rate within a stream, also right after the first packet.
# Their first packet always gives sound. That of others (WMA, Vorbis) may give none, without a mark.
_CHANGING = frozenset({"mp1", "mp2", "mp3", "aac", "aac_latm", "ac3", "eac3"})
_SOUND_BY = 0.5
_STEP = 0.02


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

    @property
    def step(self) -> float:
        """The time from the first packet to the next one."""
        following = self.times[1] - self.times[0] if len(self.times) > 1 else 0.0
        return following if 0 < following < _STEP * 10 else _STEP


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
class _File:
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


def _find(file: _File, policy: MediaPolicy, stream: int) -> tuple[list[_Stream], float]:
    """The streams a player plays with the times of their first packets, and the lowest timestamp
    of any stream."""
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
    stamps = [_seconds(row.get("pts_time")) for row in head if "D" not in str(row.get("flags"))]
    lowest = min((at for at in stamps if at is not None), default=0.0)
    if len(head) < _HEAD:
        return played, lowest  # that was all of the file
    # Further on in the file, which is read as far as that: the time for reading all of it.
    secs = policy.budget_secs(file.info, file.path.stat().st_size, stream)
    for at, one in enumerate(played):
        if not one.settled:
            args = ["-select_streams", str(one.index), "-read_intervals", f"%+#{_OWN}"]
            own = replace(one, times=[], packets=0)
            for row in file.packets(args, policy.convert_limits(secs, _LIST_BYTES))[0]:
                own.add(row)
            played[at] = own
    return played, lowest


def measured(
    path: Path, info: MediaInfo, stream: int, policy: MediaPolicy, stop: Callable[[], bool] | None = None
) -> MediaInfo:
    """``info`` with the ``start`` of its audio stream ``stream``. ``MediaRefused`` when the times
    of a stream cannot be read."""
    alone = info.stream_count == 1 and info.start_ms is not None
    if alone or info.container in WITHOUT_TIMESTAMPS:
        return info
    played, lowest = _find(_File(path, info, stop), policy, stream)
    if any(one.packets and not one.times for one in played):
        raise MediaRefused("media_check_failed", "a stream's packets have no times")
    audio = [one for one in played if one.audio]
    if stream >= len(audio) or not audio[stream].times:
        return replace(info, start=Start(zero=lowest, lowest=lowest))  # no audio: the run says so
    chosen = audio[stream]
    zero = min(one.first for one in played if one.times)
    offset = round((chosen.first - zero) * 1000)
    late = chosen.step / 2 if info.audio[stream].codec in _CHANGING else _SOUND_BY
    return replace(
        info,
        start=Start(
            zero=zero,
            lowest=lowest,
            offset_ms=offset if offset > ROUNDING_MS else 0,
            first_by=chosen.first + late,
        ),
    )

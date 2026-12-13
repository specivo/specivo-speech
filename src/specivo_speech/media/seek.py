"""Whether ffmpeg, opened at a clip's start (``-ss``), gets the audio from there.

It goes to a keyframe of one stream, mostly the picture's, at or before that moment. Where there is
none, to the first one after it: audio that starts before the picture, or before another audio stream,
is then missing from the clip's start, and so is a packet that ends after the keyframe but begins
before it. Nothing tells of it, and all of the clip would be too early. Which packets come first
depends on the container and on how it was written, so it is not worked out but tried: ffmpeg is asked
for the first frame it decodes, with the options of the run. A clip whose start is not in it is read
from the beginning of the file. Added in 0.4.0.
"""

from __future__ import annotations

from dataclasses import replace

from specivo_speech.media.packets import Timeline
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.start import SourceFile
from specivo_speech.media.timeline import Reading

_FRAME_BYTES = 4096
_CLOSE = 0.005  # seconds that a clip may be off
# The first packet of WMA gives no sound wherever the file is opened: it is not missing.
_CLOSE_WMA = 0.1


def checked(reading: Reading, file: SourceFile, stream: int, timeline: Timeline | None, policy: MediaPolicy) -> Reading:
    """``reading``, the clip of ``file`` as ``media.packets`` opens it, or from the beginning."""
    if not reading.seek_ms or timeline is None:
        return reading
    start = reading.start_ms or 0
    gap = timeline.gap_at(start)  # opened before it: the end of the audio there marks it
    needed = reading.stamp(start) if gap is None else reading.stamp(0) + gap[0]
    limits = policy.convert_limits(policy.budget_secs(file.info, file.path.stat().st_size, stream), _FRAME_BYTES)
    frames, _ = file.first_frames(stream, limits, reading.options(), 1)
    close = _CLOSE_WMA if (file.info.audio[stream].codec or "").startswith("wma") else _CLOSE
    if frames and frames[0].at <= needed + close:
        return reading
    return replace(reading, seek_ms=0, hold_ms=None)

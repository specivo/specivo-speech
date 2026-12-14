"""Prepare: from an uploaded file to the audio the recognisers get.

The input is a file in the job's scratch directory. Steps: refuse playlists by their
first bytes, probe (``media.probe``: headers first, a full probe for audio-only
files), check (audio present, streams, duration), convert the first audio stream with
the ``recognition`` preset, probe and check the output. The input's stored duration is
the output's when the input's own was unknown, estimated or a video file's header
claim, or longer than the header says. Each refusal is a ``MediaRefused`` with a fixed
code, and nothing is left in the scratch directory but the input.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.core.errors import MediaRefused
from specivo_speech.media import packets, presets
from specivo_speech.media import probe as media_probe
from specivo_speech.media.convert import tolerance_ms
from specivo_speech.media.packets import Timeline
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.presets import RECOGNITION
from specivo_speech.media.probe import MediaInfo
from specivo_speech.media.start import measured

log = logging.getLogger("media.prepare")


@dataclass(frozen=True)
class Prepared:
    source: MediaInfo  # the probe of the input
    output: MediaInfo  # the probe of the recognition audio
    path: Path  # the recognition audio, in the scratch directory


def _timeline(source: Path, info: MediaInfo, policy: MediaPolicy, stop: Callable[[], bool] | None) -> Timeline | None:
    """The packets' timeline. A transcription goes on without it: nothing of the audio is lost, and
    the stated length still bounds the silence written into gaps."""
    try:
        return packets.read(source, info, 0, policy, stop)
    except MediaRefused as exc:
        log.warning("Transcribing without the packets' timeline, its times are not checked: %s", exc.code)
        return None


def prepare_recognition(
    source: Path, workdir: Path, policy: MediaPolicy, stop: Callable[[], bool] | None = None
) -> Prepared:
    """``source`` is a file directly in ``workdir``; the output is written next to it."""
    if source.parent.resolve() != workdir.resolve():
        raise ValueError("the source must be in the working directory")
    if source.stat().st_size > policy.max_input_bytes:
        raise MediaRefused("file_too_large")
    info = media_probe.probe(source, workdir, policy, stop)
    media_probe.check(info, policy)
    info = measured(source, info, 0, policy, stop)
    timeline = _timeline(source, info, policy, stop)
    info = packets.corrected(info, timeline)
    converted = presets.convert(RECOGNITION, presets.Probed(source, info, timeline), policy, stream=0, stop=stop)
    made, stated = converted.info.duration_ms or 0, info.duration_ms or 0
    longer = made > stated + tolerance_ms(stated)
    if info.duration_ms is None or info.duration_estimated or info.has_video or longer:
        # What the headers said, or a guess: the converted audio's probe is the truth. So it is
        # when there is more than they say (a clock that went back is not in a header).
        info = info.with_duration(converted.info.duration_ms)
    return Prepared(source=info, output=converted.info, path=converted.path)

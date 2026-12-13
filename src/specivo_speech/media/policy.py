"""What the media worker accepts, and the limits of each tool run, from the settings."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from specivo_speech.core.conversions import no_muxer
from specivo_speech.core.errors import MediaRefused
from specivo_speech.core.settings import MediaSettings
from specivo_speech.media.runner import ToolLimits

if TYPE_CHECKING:
    from specivo_speech.media.probe import MediaInfo

# The lowest bit rates (kbit/s) believed of codecs that real recordings take below
# ``MEDIA_MIN_BITRATE_KBPS``. Codecs made for voice: Opus at 6 kbit/s and AMR at 4.75 are
# ordinary voice messages. For one or two channels; a file with more has packets for each of
# them (and a split writes an output for each), so there it is the rate of one channel.
VOICE_CODECS = frozenset({"opus", "amr_nb", "amr_wb", "gsm", "gsm_ms"})
# When nothing states the length: above Opus silence in long frames (2.1), below every AMR
# and GSM mode.
VOICE_KBPS = 2.0
# And when the header states it, which bounds an honest file by itself: an Opus sender with
# discontinuous transmission leaves out all but one packet in 400 ms of silence, about 25
# bytes a second with the container's.
VOICE_STATED_KBPS = 0.2
# The lowest rate MP3 has.
MP3_KBPS = 8.0

# A probe's JSON answer is small; anything bigger is refused.
_PROBE_OUTPUT_BYTES = 1024 * 1024


def _nothing(_info: MediaInfo) -> None:
    pass


@dataclass(frozen=True)
class Hooks:
    """What a run asks its caller. Added in 0.4.0."""

    stop: Callable[[], bool] | None = None  # true: stop the tool
    # Told the input's probe once it is accepted, before any output is written; may raise.
    probed: Callable[[MediaInfo], None] = _nothing


NO_HOOKS = Hooks()


@dataclass(frozen=True)
class MediaPolicy:
    max_input_bytes: int = 2 * 1024 * 1024 * 1024
    max_duration_secs: float = 6 * 3600.0
    max_streams: int = 16
    probe_timeout_secs: float = 30.0
    timeout_secs: float = 60.0
    timeout_factor: float = 0.5
    memory_bytes: int = 1024 * 1024 * 1024
    threads: int = 2
    # The lowest bit rate a real recording has: bounds how much media a file is believed
    # to hold (bytes / this rate; ``lowest_kbps`` for voice codecs and MP3). See ``budget_secs``.
    min_bitrate_kbps: int = 16
    # All outputs of one conversion job together (added in 0.2.0).
    max_output_bytes: int = 4 * 1024 * 1024 * 1024
    # The deployment's batch audio quotas (``core.quotas``; 0: none), checked again
    # with the probed duration (added in 0.3.0), and its storage quota, with the outputs the
    # probe lets expect (added in 0.4.0).
    tenant_max_queued_audio_hours: float = 0.0
    tenant_audio_hours_per_day: float = 0.0
    tenant_audio_hours_per_month: float = 0.0
    tenant_storage_gb: float = 0.0
    # The preset encoders this worker's ffmpeg has and the muxers it lacks
    # (``media.encoders``, found at the daemon's start; added in 0.3.0). None: not checked,
    # every preset is tried.
    encoders: frozenset[str] | None = None
    # The largest transcript (JSON bytes) an edit re-times (added in 0.4.0).
    max_transcript_bytes: int = 64 * 1024 * 1024

    @classmethod
    def from_settings(cls, s: MediaSettings) -> MediaPolicy:
        return cls(
            max_input_bytes=s.media_max_input_bytes,
            max_duration_secs=s.media_max_duration_secs,
            max_streams=s.media_max_streams,
            probe_timeout_secs=s.media_probe_timeout_secs,
            timeout_secs=s.media_tool_timeout_secs,
            timeout_factor=s.media_tool_timeout_factor,
            memory_bytes=s.media_tool_memory_mb * 1024 * 1024,
            threads=s.media_threads,
            min_bitrate_kbps=s.media_min_bitrate_kbps,
            max_transcript_bytes=s.transcript_render_max_mb * 1024 * 1024,
            max_output_bytes=s.media_max_output_bytes,
            tenant_max_queued_audio_hours=s.tenant_max_queued_audio_hours,
            tenant_audio_hours_per_day=s.tenant_audio_hours_per_day,
            tenant_audio_hours_per_month=s.tenant_audio_hours_per_month,
            tenant_storage_gb=s.tenant_storage_gb,
        )

    def require_writer(self, encoder: str, muxer: str) -> None:
        """``preset_unavailable`` when this worker's ffmpeg was checked and lacks
        ``encoder`` or ``muxer``: the deployment cannot write the preset, the file is not to
        blame."""
        if self.encoders is None:
            return
        if encoder not in self.encoders:
            raise MediaRefused("preset_unavailable", f"ffmpeg has no {encoder} encoder")
        if no_muxer(muxer) in self.encoders:
            raise MediaRefused("preset_unavailable", f"ffmpeg has no {muxer} muxer")

    def probe_limits(self) -> ToolLimits:
        wall = self.probe_timeout_secs
        return ToolLimits(
            wall_secs=wall,
            cpu_secs=int(wall) + 1,
            memory_bytes=self.memory_bytes,
            output_bytes=_PROBE_OUTPUT_BYTES,
        )

    def lowest_kbps(self, info: MediaInfo, stream: int = 0) -> float:
        """The lowest bit rate believed of a file whose audio stream ``stream`` is read:
        ``min_bitrate_kbps``, or less for a codec that real recordings take below it."""
        if stream >= len(info.audio):
            return self.min_bitrate_kbps
        read = info.audio[stream]
        if read.codec == "mp3":
            return min(self.min_bitrate_kbps, MP3_KBPS)
        if read.codec not in VOICE_CODECS:
            return self.min_bitrate_kbps
        stated = info.duration_ms is not None and not info.duration_estimated
        channels = read.channels if (read.channels or 0) > 2 else 1
        return min(self.min_bitrate_kbps, (VOICE_STATED_KBPS if stated else VOICE_KBPS) * (channels or 1))

    def budget_secs(self, info: MediaInfo, input_bytes: int, stream: int = 0) -> float:
        """How many seconds of media a file is given time and room for when its audio stream
        ``stream`` is read: never more than its size can hold at ``lowest_kbps``, nor than
        ``max_duration_secs``; the probed duration when it is known, smaller, and not an
        estimate. The base time of ``convert_limits`` is the floor.

        A header can claim any duration, and every output (a conversion, an edit, the
        recognition copy) holds silence where the timestamps jump (``media.timeline``).
        Without this bound a file of a few bytes would buy hours of processor time, scratch
        space and output; with it, what a file costs stays in proportion to its size."""
        budget = self.size_secs(info, input_bytes, stream)
        if info.duration_ms is not None and not info.duration_estimated:
            budget = min(info.duration_ms / 1000, budget)
        return budget

    def size_secs(self, info: MediaInfo, input_bytes: int, stream: int = 0) -> float:
        """The part of ``budget_secs`` that the size gives, whatever length is stated."""
        return min(self.max_duration_secs, input_bytes / (self.lowest_kbps(info, stream) * 125))

    def convert_limits(self, media_secs: float, output_bytes: int) -> ToolLimits:
        """A conversion of ``media_secs`` of media: a base time plus a share of the
        duration, CPU time for every thread of it, and the preset's largest output."""
        wall = self.timeout_secs + self.timeout_factor * media_secs
        return ToolLimits(
            wall_secs=wall,
            cpu_secs=int(wall * self.threads) + 1,
            memory_bytes=self.memory_bytes,
            output_bytes=output_bytes,
        )

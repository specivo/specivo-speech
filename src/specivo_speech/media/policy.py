"""What the media worker accepts, and the limits of each tool run, from the settings."""

from __future__ import annotations

from dataclasses import dataclass

from specivo_speech.core.settings import MediaSettings
from specivo_speech.media.runner import ToolLimits

# A probe's JSON answer is small; anything bigger is refused.
_PROBE_OUTPUT_BYTES = 1024 * 1024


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
        )

    def probe_limits(self) -> ToolLimits:
        wall = self.probe_timeout_secs
        return ToolLimits(
            wall_secs=wall,
            cpu_secs=int(wall) + 1,
            memory_bytes=self.memory_bytes,
            output_bytes=_PROBE_OUTPUT_BYTES,
        )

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

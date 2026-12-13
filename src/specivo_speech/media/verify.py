"""Decode check: how much audio a file the service wrote really holds.

A container's header states a duration, and a probe reports it; a truncated or
tampered file can keep a header that claims more than the file holds. Before a
conversion is reported done its output is decoded to nothing (``-f null``) once, with
``-xerror`` (the first decoding error stops it), and the decoded duration is read from
``-progress`` on standard output. The run goes through the runner like every other:
only the output's own demuxer and decoder (``formats.output_guard``, since 0.3.0), read
access to that one file, the same limits as the conversion.

The duration counts decoded **samples**, not timestamps (since 0.3.0): ``asetpts=N/SR/TB``
gives every frame the time of the samples before it, so ``out_time_us`` is the number
of samples over the sample rate. A gap in the file's timestamps adds nothing; the
usage record of a conversion is this duration. It is used on the service's own outputs,
whose sample rate is fixed (a rate change mid-stream restarts the count: see
``media.timeline.fill_gaps``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from specivo_speech.core.error_text import safe_error
from specivo_speech.core.errors import MediaRefused
from specivo_speech.media.formats import FILE_DECODE, InputGuard
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.runner import INPUT, LIMIT_REASONS, Arg, Tool, ToolCall, ToolFailed, ToolIO, run_media_tool

log = logging.getLogger("media.verify")

# ``-progress`` writes a few hundred bytes every half second of wall time.
_PROGRESS_BYTES = 1024 * 1024
_OUT_TIME = b"out_time_us="
# Each frame's time is the count of samples before it: the clock of the decoded audio,
# whatever the container's timestamps say.
SAMPLE_CLOCK = "asetpts=N/SR/TB"

_TEMPLATE: tuple[Arg, ...] = (
    "-threads",
    "1",
    "-xerror",
    "-i",
    INPUT,
    "-map",
    "0:a:0",
    "-af",
    SAMPLE_CLOCK,
    "-f",
    "null",
    "-progress",
    "pipe:1",
    "-",
)


def parse_progress(stdout: bytes) -> int:
    """The decoded duration in whole milliseconds: the last ``out_time_us``, on the
    sample clock (0 when none, or ``N/A``: nothing was decoded)."""
    last = 0
    for line in stdout.splitlines():
        if line.startswith(_OUT_TIME):
            value = line[len(_OUT_TIME) :].strip()
            last = int(value) if value.isdigit() else 0
    return last // 1000


def decoded_ms(
    path: Path,
    policy: MediaPolicy,
    media_secs: float,
    stop: Callable[[], bool] | None = None,
    guard: InputGuard = FILE_DECODE,
) -> int:
    """Decode ``path`` (inside its own directory, which becomes the run's working
    directory) and return how many milliseconds of audio it held. A file that does not
    decode is ``media_check_failed``; a run past the limits ``media_limit_exceeded``;
    ``ToolFailed`` (``signal``) and ``ToolStopped`` pass through. ``guard``: the
    output's own (``formats.output_guard``) for an output the service wrote."""
    limits = policy.convert_limits(media_secs, _PROGRESS_BYTES)
    try:
        result = run_media_tool(
            ToolCall(Tool.FFMPEG, _TEMPLATE, guard, limits),
            ToolIO(workdir=path.parent, input_path=path),
            stop,
        )
    except ToolFailed as exc:
        if exc.reason == "signal":
            raise
        log.debug("The output did not decode: %s", safe_error(exc))
        if exc.reason in LIMIT_REASONS:
            raise MediaRefused("media_limit_exceeded", f"decode check {exc.reason}", limit=exc.reason) from exc
        raise MediaRefused("media_check_failed", f"decode check {exc.reason}", crashed=exc.reason == "crash") from exc
    return parse_progress(result.stdout)

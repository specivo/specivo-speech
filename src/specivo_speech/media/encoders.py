"""Which formats the installed ffmpeg can write: checked once at a media worker's start.

A deployment's ffmpeg may be built without an encoder (``libopus`` of the ``playback``
preset, the native ``aac`` of ``playback-aac``, ``libmp3lame``) or a muxer (``webm``, ``ogg``,
``mp4``, ``flac``, ``wav``, ``mp3``). Without this check such a conversion fails in ffmpeg and reads as
``unsupported_input``, which blames the file. The media worker runs ``ffmpeg -encoders`` and
``ffmpeg -muxers`` through the runner (the same launcher and sandbox as every tool run, no
input file), keeps the encoders of ``core.conversions.ENCODERS`` it found and the
``MUXERS`` it did not (``no_muxer``), refuses a preset it cannot write with
``preset_unavailable`` (``MediaPolicy.require_writer``) and records the list on its worker
row, with ``TAKES_OUTPUTS``: this release runs custom formats and edits of one output per channel
(added in 0.4.0). From the row the API answers ``GET /v1/capabilities`` and refuses such a request at submit.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from specivo_speech.core.conversions import ENCODERS, MUXERS, TAKES_OUTPUTS, no_muxer
from specivo_speech.media import formats, runner

_LIMITS = runner.ToolLimits(wall_secs=15, cpu_secs=10, memory_bytes=0, output_bytes=1024 * 1024)


def _entries(listing: bytes) -> Iterator[tuple[str, str]]:
    """The flags and the name of each line after the ``---`` rule of a listing
    (``<flags> <name> <description>``)."""
    started = False
    for raw in listing.decode("ascii", "replace").splitlines():
        line = raw.strip()
        if not started:
            started = line.startswith("---")
            continue
        parts = line.split(maxsplit=2)
        if len(parts) >= 2:
            yield parts[0], parts[1]


def parse(listing: bytes) -> frozenset[str]:
    """The audio encoders of ``ffmpeg -encoders`` (their flags start with ``A``) that a
    preset uses."""
    return frozenset(name for flags, name in _entries(listing) if flags.startswith("A") and name in ENCODERS)


def parse_muxers(listing: bytes) -> frozenset[str]:
    """The muxers of ``ffmpeg -muxers`` (flag ``E``) that a preset uses."""
    names = {name for flags, joined in _entries(listing) if "E" in flags for name in joined.split(",")}
    return MUXERS & names


def available(workdir: Path) -> frozenset[str]:
    """What the installed ffmpeg has for the presets and custom formats: its encoders, ``no_muxer``
    of each muxer it lacks, and ``TAKES_OUTPUTS``. The tool runs in ``workdir``. Raises what the runner raises
    (``ToolFailed``, ``SandboxFailed``, ``FileNotFoundError`` without ffmpeg)."""

    def ask(query: str) -> bytes:
        call = runner.ToolCall(runner.Tool.FFMPEG, [query], formats.FILE_PROBE, _LIMITS)
        return runner.run_media_tool(call, runner.ToolIO(workdir)).stdout

    lacking = MUXERS - parse_muxers(ask("-muxers"))
    return parse(ask("-encoders")) | {no_muxer(muxer) for muxer in lacking} | {TAKES_OUTPUTS}

"""Edits: silence, beep or cut ranges of one audio stream, checked before it counts.

The options and range rules are ``core.edits``; the sample work is
``media.edit_audio``. ``edit`` runs:

1. **Probe** the input (``media.probe``) and refuse what the media worker never
   processes; choose the stream; resolve the output format (``core.edits.resolve``:
   the preset asked for, or ``same``).
2. **Decode** the stream once to raw PCM at the output's sample rate and channel count
   (16-bit; 32-bit for the lossless ``archive``), with the gaps of the source's
   timestamps filled with silence (``media.timeline``): a range read off a player or a
   transcript meets the same audio. Its length is the source's measured duration, also
   for a video or a file whose header only estimates it. It must be all of the source
   (``convert.check_whole``): a decode that fills the time budget was cut there, and one
   that holds less than an exact header says lost audio; both are ``media_check_failed``.
3. **Apply** the ranges against that duration (``core.edits.apply``: merge, clamp,
   pad; a range that starts at or after the end is ``range_out_of_bounds``; one too
   short to verify in the output's codec ``range_too_short``) and change the PCM in
   place (``edit_audio.render``).
4. **Encode** the PCM to the output format. The encode reads only raw PCM
   (``formats.PCM_INPUT``: the ``s16le`` / ``s32le`` demuxers and PCM decoders), never
   the client's container. Opus is written in VoIP mode (``-application voip``): in
   the default mode its decoder rings for about 300 ms into a silenced range.
5. **Verify** the taken copy of the output: the probe (one audio stream of the
   format's codec, rate and channels); a full decode with ``-xerror`` to raw PCM,
   whose length is the output's decoded duration (it must match the declared one and
   the source's length less the cuts, within ``CUT_TOLERANCE_MS``); every ``silence``
   window peaks at or below ``SILENCE_MAX_DBFS`` on every channel; every ``beep``
   window holds the tone (``BEEP_MIN_TONE_SHARE`` of its energy, its level within
   ``BEEP_LEVEL_TOLERANCE_DB``). The windows are the applied ranges on the output's
   timeline (``core.timemap``), less the codec's guard (``core.edits.measured_window``).
   Any failure is ``media_check_failed`` and nothing is kept.

Every command is fixed strings and validated integers (the stream index, the rate,
the channel count, the time budget with three decimals); the ranges never reach a
command. The decoded PCM files are opened without following links, as regular files
with one link and at most their size cap, after the tool is gone (``edit_audio.adopt``);
the encoded output is taken (``take_output``) like a conversion's.
"""

from __future__ import annotations

import logging
import math
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from specivo_speech.core import edits, timemap
from specivo_speech.core.conversions import Preset
from specivo_speech.core.edits import Action, Applied, EditOptions, Range
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.errors import MediaRefused
from specivo_speech.core.output_sizes import sixteen_bit
from specivo_speech.media import convert as media_convert
from specivo_speech.media import edit_audio, packets
from specivo_speech.media import probe as media_probe
from specivo_speech.media.convert import (
    BITEXACT,
    Expectation,
    OutputFormat,
    check_clear,
    check_fits,
    check_gaps,
    check_output,
    check_whole,
    encoder_args,
    stream_args,
    targets,
    written_secs,
)
from specivo_speech.media.edit_audio import Layout, Window
from specivo_speech.media.formats import FILE_DECODE, PCM_INPUT
from specivo_speech.media.packets import Timeline
from specivo_speech.media.policy import NO_HOOKS, Hooks, MediaPolicy
from specivo_speech.media.probe import MediaInfo
from specivo_speech.media.room import require_room
from specivo_speech.media.runner import (
    INPUT,
    OUTPUT,
    Arg,
    Tool,
    ToolCall,
    ToolFailed,
    ToolIO,
    ToolLimits,
    run_media_tool,
    take_output,
)
from specivo_speech.media.timeline import Reading, converted

log = logging.getLogger("media.edit")

_PCM_SLACK_BYTES = 1024 * 1024
_VOIP = ("-application", "voip")


# -- the commands --------------------------------------------------------------------------


def _pcm_out(layout: Layout) -> list[Arg]:
    return [
        "-ac", str(int(layout.channels)), "-ar", str(int(layout.sample_rate)),
        "-c:a", f"pcm_{layout.ffmpeg_format}", "-f", layout.ffmpeg_format, OUTPUT,
    ]  # fmt: skip


def decode_template(stream: int, layout: Layout, longest_ms: int, reading: Reading) -> list[Arg]:
    """One audio stream of a source to raw PCM of ``layout``, every sample at its own time, at
    most ``longest_ms`` (the runner adds the input guard and its flags)."""
    # One thread: another takes from the memory that the silence of a gap needs.
    head: list[Arg] = ["-threads", "1", "-filter_threads", "1", *reading.options()]
    pcm = converted(layout.sample_rate, layout.channels, "s16" if layout.width == 2 else "s32")
    return [*head, *stream_args(stream), "-af", f"{pcm},{reading.filters(longest_ms)}", *_pcm_out(layout)]


def encode_template(fmt: OutputFormat, layout: Layout, threads: int) -> list[Arg]:
    """The edited PCM to the output format."""
    raw: list[Arg] = ["-f", layout.ffmpeg_format, "-ar", str(int(layout.sample_rate)), "-ac", str(int(layout.channels))]
    head: list[Arg] = ["-threads", str(int(threads)), *raw, "-i", INPUT, "-map", "0:a:0", "-map_metadata", "-1"]
    return [*head, *BITEXACT, *encoder_args(fmt)]


def check_template(layout: Layout) -> list[Arg]:
    """The output decoded back to raw PCM of the same layout; the first error stops it."""
    return ["-threads", "1", "-xerror", "-i", INPUT, "-map", "0:a:0", *_pcm_out(layout)]


# -- the output format ---------------------------------------------------------------------


def output_of(options: EditOptions, info: MediaInfo) -> tuple[OutputFormat, Layout, Preset]:
    """The output's format, the working PCM layout, and the preset that made it."""
    stream = media_convert.choose_stream(info, options.stream)
    chosen = edits.resolve(options.output, stream.codec, info.container)
    (target,) = targets(chosen, stream)
    fmt = target.format
    if fmt.codec == "opus":
        fmt = replace(fmt, encoder_options=_VOIP)
    width = 4 if chosen.preset == Preset.ARCHIVE and not sixteen_bit(stream.codec) else 2
    return fmt, Layout(fmt.sample_rate, fmt.channels, width), chosen.preset


# -- running the tools ---------------------------------------------------------------------


def _refused(exc: ToolFailed, what: str) -> MediaRefused:
    if exc.reason == "signal":
        raise exc
    log.debug("ffmpeg failed (%s): %s", what, safe_error(exc))
    refusal = media_convert.refusal(exc)
    if what == "input":
        return refusal
    if refusal.code == "media_limit_exceeded":
        return refusal
    return MediaRefused("media_check_failed", f"{what} {exc.reason}", crashed=refusal.crashed)


@dataclass(frozen=True)
class _Run:
    workdir: Path
    policy: MediaPolicy
    stop: Callable[[], bool] | None
    secs: float  # the source's time budget (``MediaPolicy.budget_secs``)
    expect: Expectation  # what the decoded source is checked against
    timeline: Timeline | None
    reading: Reading

    def tool(self, call: ToolCall, io: tuple[Path, Path], what: str) -> float:
        """Run one ffmpeg call from ``io[0]`` into ``io[1]`` (created by the runner); its
        seconds."""
        try:
            result = run_media_tool(call, ToolIO(workdir=self.workdir, input_path=io[0], output_path=io[1]), self.stop)
        except ToolFailed as exc:
            raise _refused(exc, what) from exc
        return result.seconds

    def pcm_limits(self, max_bytes: int) -> ToolLimits:
        return self.policy.convert_limits(self.secs, max_bytes)


def pcm_cap(layout: Layout, secs: float) -> int:
    return int(written_secs(secs) * layout.sample_rate * layout.frame_bytes) + _PCM_SLACK_BYTES


def _check_room(workdir: Path, pcm_bytes: int, output_bytes: int) -> None:
    """Room for the working PCM, the output and its taken copy (the output's own decode
    comes after the working PCM is gone): ``media.room``."""
    require_room(workdir, pcm_bytes + 2 * output_bytes, "the edit")


# -- verification ----------------------------------------------------------------------------


def windows(applied: Applied, spans: list[dict[str, Any]], codec: str, fade_ms: int) -> list[Window]:
    """The measured windows of the ``silence`` and ``beep`` ranges, on the output's timeline."""
    guard = edits.GUARD_MS.get(codec, max(edits.GUARD_MS.values()))
    found: list[Window] = []
    for r in applied.ranges:
        if r.action == Action.CUT:
            continue
        mapped = timemap.map_range(spans, r.start_ms, r.end_ms)
        if mapped is None:
            continue
        start, end = edits.measured_window(Range(*mapped, r.action), guard, fade_ms)
        if end > start:
            found.append(Window(r.action, start, end))
    return found


def _dbfs(peak: int, layout: Layout) -> float | None:
    """A peak in dBFS, one decimal; None for digital silence."""
    return round(20 * math.log10(peak / layout.full_scale), 1) if peak else None


def judge(measured: edit_audio.Measured, layout: Layout, expected_ms: int) -> dict[str, Any]:
    """The verification summary of a measured output; ``media_check_failed`` when it fails."""
    decoded_ms = layout.ms(measured.frames)
    problems = list(measured.failed or [])
    if abs(decoded_ms - expected_ms) > edits.CUT_TOLERANCE_MS:
        problems.append(f"decoded {decoded_ms} ms, expected {expected_ms} ms")
    limit = layout.full_scale * 10 ** (edits.SILENCE_MAX_DBFS / 20)
    if measured.silence_peak > limit:
        problems.append(f"a silenced range peaks at {_dbfs(measured.silence_peak, layout)} dBFS")
    share, off_db = measured.beep_worst_share, measured.beep_worst_level_db
    if share is not None and share < edits.BEEP_MIN_TONE_SHARE:
        problems.append(f"a beep range is {share:.2f} tone")
    if off_db is not None and off_db > edits.BEEP_LEVEL_TOLERANCE_DB:
        problems.append(f"a beep range is {off_db:.1f} dB off its level")
    if problems:
        raise MediaRefused("media_check_failed", "; ".join(problems))
    return {
        "silence_max_dbfs": edits.SILENCE_MAX_DBFS,
        "silence_peak_dbfs": _dbfs(measured.silence_peak, layout),
        "beep_min_tone_share": round(share, 3) if share is not None else None,
        "expected_duration_ms": expected_ms,
        "decoded_duration_ms": decoded_ms,
    }


# -- the edit ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Edited:
    """A checked edit in the scratch directory."""

    source: MediaInfo  # the probe of the input, with the decoded duration
    output: media_convert.Output  # the checked copy, its probe with the decoded duration
    preset: Preset
    applied: Applied
    spans: list[dict[str, Any]]  # the time map's spans
    verification: dict[str, Any]
    windows: int  # silence and beep windows measured
    tool_secs: float


def _decode(run: _Run, source: Path, stream: int, layout: Layout) -> tuple[int, float]:
    """An audio stream of the source as raw PCM; the open descriptor of it and the tool's
    seconds."""
    cap = pcm_cap(layout, run.secs)
    if cap > run.policy.max_output_bytes:
        raise MediaRefused("media_limit_exceeded", f"the decoded audio would take {cap} bytes")
    pcm = run.workdir / "edit-source.pcm"
    longest_ms = round(written_secs(run.secs) * 1000)
    template = decode_template(stream, layout, longest_ms, run.reading)
    seconds = run.tool(ToolCall(Tool.FFMPEG, template, FILE_DECODE, run.pcm_limits(cap)), (source, pcm), "input")
    return edit_audio.adopt(pcm, cap, write=True), seconds


def _encode(run: _Run, fmt: OutputFormat, layout: Layout) -> tuple[Path, float]:
    """The edited PCM to the output format; the taken copy, and the tool's seconds."""
    pcm = run.workdir / "edit-source.pcm"
    written = run.workdir / f"edit-output.{fmt.extension}"
    cap = min(fmt.max_output_bytes(written_secs(run.secs)), run.policy.max_output_bytes)
    limits = run.policy.convert_limits(run.secs, cap)
    # The M4A muxer reads back what it wrote to move its index to the front.
    call = ToolCall(
        Tool.FFMPEG, encode_template(fmt, layout, run.policy.threads), PCM_INPUT, limits, fmt.rereads_output
    )
    seconds = run.tool(call, (pcm, written), "encode")
    pcm.unlink()
    checked = Path(tempfile.mkdtemp(prefix="checked-", dir=run.workdir))
    copy = take_output(written, checked, cap)
    written.unlink()
    return copy, seconds


@dataclass(frozen=True)
class _Plan:
    fmt: OutputFormat
    layout: Layout
    options: EditOptions


@dataclass(frozen=True)
class _Checked:
    output: media_convert.Output
    verification: dict[str, Any]
    windows: int
    seconds: float


def _verify(run: _Run, copy: Path, plan: _Plan, ranges: tuple[Applied, list[dict[str, Any]]]) -> _Checked:
    """Probe, decode and measure the output (see the module docstring)."""
    applied, spans = ranges
    fmt, layout = plan.fmt, plan.layout
    info = media_convert.probe_output(copy, run.policy, run.stop)
    media_convert.check_format(fmt, info)
    decoded = copy.parent / "decoded.pcm"
    cap = pcm_cap(layout, run.secs)
    call = ToolCall(Tool.FFMPEG, check_template(layout), fmt.guard, run.pcm_limits(cap))
    seconds = run.tool(call, (copy, decoded), "decode check")
    fd = edit_audio.adopt(decoded, cap, write=False)
    try:
        found = windows(applied, spans, fmt.codec, plan.options.fade_ms)
        measured = edit_audio.measure(fd, layout, found, plan.options.beep, run.stop)
    finally:
        os.close(fd)
        decoded.unlink()
    decoded_ms = layout.ms(measured.frames)
    # The declared length agrees with the decoded one; never longer than the maximum.
    check_output(fmt, info, max(decoded_ms, 1), Expectation(max_ms=round(run.policy.max_duration_secs * 1000)))
    verification = judge(measured, layout, spans[-1]["out_end_ms"])
    output = media_convert.Output(copy, info.with_duration(decoded_ms), fmt, None)
    return _Checked(output, verification, len(found), seconds)


def _apply(options: EditOptions, source_ms: int, codec: str) -> Applied:
    try:
        applied = edits.apply(options.ranges, options.pad_ms, source_ms)
    except edits.InvalidRanges as exc:
        raise MediaRefused("range_out_of_bounds", str(exc)) from exc
    short = edits.too_short(applied.ranges, codec, options.fade_ms)
    if short:
        raise MediaRefused("range_too_short", short[0][1])
    return applied


def _remove(workdir: Path) -> None:
    for entry in workdir.iterdir():
        if entry.name.startswith("checked-") and entry.is_dir():
            shutil.rmtree(entry, ignore_errors=True)
        elif entry.name.startswith("edit-"):
            entry.unlink(missing_ok=True)


def _run_edit(run: _Run, source: Path, info: MediaInfo, options: EditOptions) -> Edited:
    fmt, layout, preset = output_of(options, info)
    run.policy.require_writer(fmt.encoder, fmt.muxer)
    if any(r.action == Action.BEEP for r in options.ranges) and options.beep.frequency_hz > layout.sample_rate * 0.45:
        detail = f"{options.beep.frequency_hz} Hz in audio at {layout.sample_rate} Hz"
        raise MediaRefused("beep_too_high", detail)
    _check_room(run.workdir, pcm_cap(layout, run.secs), fmt.max_output_bytes(written_secs(run.secs)))
    fd, tool_secs = _decode(run, source, options.stream, layout)
    try:
        frames = os.fstat(fd).st_size // layout.frame_bytes
        if frames == 0:
            raise MediaRefused("unsupported_input", "no audio decoded")
        source_ms = layout.ms(frames)
        check_whole(source_ms, run.expect)
        check_gaps(source_ms, run.timeline)
        applied = _apply(options, source_ms, fmt.codec)
        edit_audio.render(fd, layout, applied.ranges, (options.beep, options.fade_ms), run.stop)
    finally:
        os.close(fd)
    spans = timemap.spans_for_ranges(source_ms, [(str(r.action), r.start_ms, r.end_ms) for r in applied.ranges])
    copy, seconds = _encode(run, fmt, layout)
    checked = _verify(run, copy, _Plan(fmt, layout, options), (applied, spans))
    return Edited(
        source=info.with_duration(source_ms),
        output=checked.output,
        preset=preset,
        applied=applied,
        spans=spans,
        verification=checked.verification,
        windows=checked.windows,
        tool_secs=round(tool_secs + seconds + checked.seconds, 3),
    )


def edit(source: Path, workdir: Path, options: EditOptions, policy: MediaPolicy, hooks: Hooks = NO_HOOKS) -> Edited:
    """Edit ``source`` (a file directly in ``workdir``) as ``options`` say and check the
    output. Raises ``MediaRefused``, ``ScratchFull``, ``ToolStopped`` or ``ToolFailed``
    (``signal``: killed from outside); leaves only the input behind when it raises."""
    if source.parent.resolve() != workdir.resolve():
        raise ValueError("the source must be in the working directory")
    if source.stat().st_size > policy.max_input_bytes:
        raise MediaRefused("file_too_large")
    info = media_probe.probe(source, workdir, policy, hooks.stop)
    media_probe.check(info, policy)
    media_convert.choose_stream(info, options.stream)
    timeline = packets.read(source, info, options.stream, policy, hooks.stop)
    check_clear(info, timeline)
    info = packets.corrected(info, timeline)
    secs = policy.budget_secs(info, source.stat().st_size, options.stream)
    expect = Expectation.of(info, policy.max_duration_secs).within(info, options.stream, policy, source.stat().st_size)
    check_fits(expect)
    run = _Run(workdir, policy, hooks.stop, secs, expect, timeline, packets.reading(info, timeline))
    hooks.probed(info)
    try:
        return _run_edit(run, source, info, options)
    except BaseException:
        _remove(workdir)
        raise

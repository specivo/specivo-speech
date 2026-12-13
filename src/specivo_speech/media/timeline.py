"""The source's timeline in an output: how ffmpeg reads the timestamps of a recording.

A recorder that pauses, or a sender with discontinuous transmission (Opus leaves packets out
in silence), leaves gaps in the timestamps. Written without them the rest of the recording
moves forward, and a moment read off a player or a transcript no longer meets the same audio.
So every output fills a gap with silence:

- a conversion with ``fill_gaps``, which also trims an overlap;
- an edit and the recognition copy of a transcription with ``keep_all``, which never drops
  audio: where the timestamps go back, what follows is moved on. Both use the same filter, so
  the times of a transcript are those of an edit.

ffmpeg holds the whole silence of one gap in memory. One that does not fit in the tool's limit
(``MEDIA_TOOL_MEMORY_MB``) is written short, with exit status 0: the runner fails such a run
(``media_limit_exceeded``), so an output never has wrong times.

A recording without gaps comes out byte for byte as without either filter. Audio that starts
after the picture starts at 0 in every output: only what lies between samples is filled.

How much silence a file may have written into it is bounded by the caller
(``media.policy.MediaPolicy.budget_secs``). Added in 0.4.0.
"""

from __future__ import annotations

from specivo_speech.core.conversions import MAX_CLIP_MS

# A gap in the input's timestamps becomes silence (and an overlap is trimmed), so every
# output's samples cover its timeline: a WebM or M4A output never declares more than it
# holds, FLAC outputs keep the input's timeline as the others do, and the decode check (which
# counts samples) agrees with the output's declared length. Not ``asetpts=N/SR/TB``: ffmpeg
# rebuilds the filter graph when the input's sample rate changes, which restarts its sample
# count and sends the timestamps back (the muxer then drops or overwrites audio).
GAP_FILL = "aresample=async=1"

# Before the fill in ``keep_all``: the clock of the samples written so far (register 1), which jumps on
# over a gap and never goes back. Register 0: how far the rest of the recording was moved on
# because its timestamps went back. Less than 100 ms either way is a container's rounding
# (``aresample`` ignores as much).
_FORWARD = (
    "asetpts='"
    "st(0,if(N,if(lt(PTS+ld(0),ld(1)-0.1/TB),ld(1)-PTS,ld(0)),0));"
    "st(2,if(N,if(gt(PTS+ld(0),ld(1)+0.1/TB),PTS+ld(0),ld(1)),PTS));"
    "st(1,ld(2)+NB_SAMPLES/SR/TB);"
    "ld(2)'"
)

# ffmpeg closes a gap of more than 10 seconds in an Ogg file by itself (it takes it for a
# restarted clock): keep it. A clock that really goes back is still corrected.
_LONGEST_GAP = ("-dts_delta_threshold", str(MAX_CLIP_MS // 1000))


def _until(longest_ms: int) -> str:
    """Audio from after ``longest_ms``, where the run stops, is moved up to a second past it:
    a gap is then filled up to there and no further, so a jump in the timestamps of a file
    takes no more memory than the run may write, and a run that was cut still shows it."""
    return f"asetpts='min(PTS,STARTPTS+{int(longest_ms) // 1000 + 2}/TB)'"


def at_most(longest_ms: int) -> str:
    """The filter that stops a run after ``longest_ms`` of samples. ``-t`` does not: it counts
    from time 0, so audio that starts later is cut earlier, and the cut does not show."""
    return f"atrim=duration={longest_ms / 1000:.3f}"


def fill_gaps(longest_ms: int) -> str:
    """The filter that fills gaps and trims overlaps, in a run of ``longest_ms``."""
    return f"{_until(longest_ms)},{GAP_FILL},{at_most(longest_ms)}"


def keep_all(longest_ms: int, rate: int, channels: int, sample_fmt: str) -> str:
    """The filter that writes every sample of the input at its own time, in a run of
    ``longest_ms``. It converts to the output's format first (as ffmpeg would at the end, byte
    for byte): the silence of a gap then takes several times less memory."""
    layout = {1: ":ochl=mono", 2: ":ochl=stereo"}.get(channels, "")
    return f"aresample=osr={int(rate)}{layout}:osf={sample_fmt},{_FORWARD},{fill_gaps(longest_ms)}"


def reading(container: str) -> tuple[str, ...]:
    """ffmpeg's options for the timestamps of an input in ``container``."""
    return _LONGEST_GAP if container == "ogg" else ()

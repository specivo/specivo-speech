"""The source's timeline in an output: how ffmpeg reads the timestamps of a recording.

A recorder that pauses, or a sender with discontinuous transmission (Opus leaves packets out
in silence), leaves gaps in the timestamps. Written without them the rest of the recording
moves forward, and a moment read off a player or a transcript no longer meets the same audio.
So every output (a conversion, an edit, the recognition copy of a transcription) is written
through one filter, ``Reading.filters``, and a time means the same audio in all of them:

- **Every sample is kept, in order.** An output has a clock of its own, the samples written so
  far. It never goes back.
- **A gap is silence.** A packet more than ``SLACK`` ahead of the clock moves it there.
- **A late packet changes nothing.** Timestamps taken from a wall clock, or a stall of the
  sender, put packets behind the samples before them, with timestamps that still go up. They
  are written where the clock is, and the next gap is only filled up to its own timestamp: the
  output is ahead by the longest delay at most, however often it happens.
- **A clock set back starts again.** A timestamp that is lower than the one before it by
  ``RESTART`` or more (files joined end to end, an encoder that restarted) begins a new stretch,
  which counts on from the one before: later gaps in it keep their full length. Steps back of
  less are added up, and what goes forward again is taken off, until they reach ``RESTART``.
  Below it nothing is lost either, but the next gap is shorter by the step.

``media.packets`` follows the same rule over the packets alone (no decoding): it tells where a
clip starts and how long the output must be.

ffmpeg holds the whole silence of one gap in memory. One that does not fit in the tool's limit
(``MEDIA_TOOL_MEMORY_MB``) is written short, with exit status 0: the runner fails such a run
(``media_limit_exceeded``), so an output never has wrong times.

- **Audio that starts late is silent until then.** Time 0 is the moment a player shows as 0
  (``media.start``); what lies between it and the first sample is written like a gap.

A recording without gaps whose audio starts first comes out byte for byte as without the filter.

How much silence a file may have written into it is bounded by the caller
(``media.policy.MediaPolicy.budget_secs``). Added in 0.4.0.
"""

from __future__ import annotations

from dataclasses import dataclass

# Less than this either way is a container's rounding (``aresample`` ignores as much).
SLACK = 0.1
# The seconds a clock must go back to count as restarted. Corrections of a system clock and
# packets out of order are shorter; a recording that another one is joined to is longer.
RESTART = 1.0
# In MPEG-TS a jump ahead of more than this is a restarted clock too (its timestamps start
# anywhere): no silence is written.
TS_LONGEST_GAP = 10.0

# The silence of the gaps ``_clock`` leaves. Not ``asetpts=N/SR/TB``: ffmpeg rebuilds the filter
# graph when the input's sample rate changes, which restarts its sample count and sends the
# timestamps back (the muxer then drops or overwrites audio).
GAP_FILL = "aresample=async=1"

# For the encoded packets: each one follows the one before. Every sample is written, so nothing is
# lost by it, and the time a rebuilt filter graph starts again at does not reach the file.
END_TO_END = "setts=ts='if(N,PREV_OUTPTS+PREV_OUTDURATION,PTS)'"

# ffmpeg corrects the timestamps of these by rules of its own (a gap of more than 10 seconds is
# closed, every packet more than 100 ms late moves the rest on): read them as they are.
_CORRECTED = ("ogg", "mpegts")
_AS_THEY_ARE = ("-copyts", "-start_at_zero")

# What the timestamps of packets are moved on by, in seconds, once the clock has gone back to the
# first sample: the start of a file is then told from a later part that has the same timestamps.
_AGAIN = 1_000_000_000
_WITHIN = 0.001  # no frame is as short


def longest_gap(container: str) -> float | None:
    return TS_LONGEST_GAP if container == "mpegts" else None


def _clock(longest: float | None, *, flat: bool) -> str:
    """The rule of the module docstring. Registers: 0 how far the stretch is moved on, 1 the
    clock, 2 this frame's time, 3 the timestamp before, 4 where its samples end, 5 the small
    steps back. ``flat``: the clock alone."""
    if flat:
        return "asetpts='st(2,if(N,ld(1),PTS));st(1,ld(2)+NB_SAMPLES/SR/TB);ld(2)'"
    close = f"st(0,ld(0)-if(gt(PTS-ld(4),{longest:g}/TB),PTS-ld(4),0));" if longest is not None else ""
    return (
        "asetpts='"
        "if(N,0,st(0,0)+st(1,PTS)+st(3,PTS)+st(4,PTS)+st(5,0));"
        f"if(gt(ld(3)-PTS,{SLACK:g}/TB),st(5,ld(5)+ld(4)-PTS),"
        f"if(gt(PTS-ld(4),{SLACK:g}/TB),st(5,max(0,ld(5)-PTS+ld(4)))));"
        f"if(gte(ld(5),{RESTART:g}/TB),st(0,ld(0)+ld(5))+st(5,0));"
        f"{close}"
        f"st(2,if(gt(PTS+ld(0),ld(1)+{SLACK:g}/TB),PTS+ld(0),ld(1)));"
        "st(3,PTS);st(4,PTS+NB_SAMPLES/SR/TB);"
        "st(1,ld(2)+NB_SAMPLES/SR/TB);"
        "ld(2)'"
    )


def _secs(ms: float) -> str:
    return f"{ms / 1000:.3f}"


@dataclass(frozen=True)
class Reading:
    """How a run reads an input in ``container``: all of it, or a clip of it."""

    container: str = ""
    # The samples are the timeline: clocks that only go to and fro (``media.packets``).
    flat: bool = False
    # A clip: its start and end (None: as long as the run) on the input's timeline.
    start_ms: int | None = None
    end_ms: int | None = None
    # Where decoding starts (``-ss``); 0: at the start of the file.
    seek_ms: int = 0
    # Audio from before this only marks the start of a gap: it is moved up to here, so no more
    # silence is made than the clip needs.
    hold_ms: int | None = None
    # How much later than the file the audio starts. With ``-start_at_zero`` ffmpeg counts from
    # the streams it reads, a clip counts from the file's start.
    late_ms: int = 0
    # The file's timestamp, in seconds, that a player shows as 0, where ffmpeg would count from
    # another (``media.start``): the run then takes the timestamps as they are and counts from it.
    zero: float | None = None
    # The timestamp of the first frame that decodes, when it is later than that or than the clip:
    # what lies before it is written as silence.
    first: float | None = None
    # How many seconds later than their timestamps the frames before ``settled`` are written.
    behind: float = 0.0
    settled: float = 0.0
    plain: bool = True  # with ``first``: the timestamps are the output's times everywhere

    @property
    def _absolute(self) -> bool:
        return self.container in _CORRECTED

    def options(self) -> tuple[str, ...]:
        """ffmpeg's options before the input."""
        if self.zero is not None:
            again = () if self.first is None else ("-bsf:a", _told_apart(self.first))
            if not self.seek_ms:
                return ("-copyts", *again)
            # By the file's timestamps: what ffmpeg takes for its start may be the audio's. It
            # would cut what it decodes by that start too, so the filters do it.
            return ("-copyts", "-noaccurate_seek", "-seek_timestamp", "1", "-ss", f"{self._opened_at:.6f}", *again)
        at = max(0, self.seek_ms - self.late_ms) if self._absolute else self.seek_ms
        seek = ("-ss", _secs(at)) if at else ()
        return (*(_AS_THEY_ARE if self._absolute else ()), *seek)

    @property
    def _opened_at(self) -> float:
        return (self.zero or 0.0) + self.seek_ms / 1000

    def stamp(self, ms: int) -> float:
        """The timestamp, in seconds, that the decoder gives to this moment of the output, in a run
        that opens the input at ``seek_ms``."""
        if self.zero is not None:
            return self.zero + ms / 1000
        return (ms - (self.late_ms if self._absolute else self.seek_ms)) / 1000

    def length_ms(self, longest_ms: int) -> int:
        """What the run writes at most."""
        if self.start_ms is None or self.end_ms is None:
            return longest_ms
        return min(longest_ms, self.end_ms - self.start_ms)

    def filters(self, longest_ms: int, written: str = "") -> str:
        """The filter chain that writes every sample at its own time, ``length_ms`` at most.

        Audio from after that is moved up to two seconds past it: a gap is then filled up to
        there and no further, so a jump in the timestamps of a file takes no more memory than
        the run may write, and a run that was cut still shows it. The bound counts samples.
        ``-t`` does not: it counts from time 0, so audio that starts later is cut earlier, and
        the cut does not show. ``written``: the conversion (``converted``) that comes first."""
        length = self.length_ms(longest_ms)
        before = f"{written}," if written else ""
        if self.first is not None:
            return self._from_silence(length, before)
        return f"{before}{self._from_audio(length)}"

    def _from_audio(self, length: int) -> str:
        """The chain of a run that starts with audio, or with a clip of it."""
        clock = _clock(longest_gap(self.container), flat=self.flat)
        if self.start_ms is None:
            until = f"asetpts='min(PTS,STARTPTS+{length // 1000 + 2}/TB)'"
            return f"{clock},{until},{GAP_FILL},{at_most(length)}"
        shift = self.late_ms if self._absolute else self.seek_ms  # ``-ss`` counts from itself
        count = ""
        if self.zero is not None:
            shift, count = 0, f"asetpts='round(PTS-{self.zero:.6f}/TB)',"
            if self.seek_ms:
                count = f"atrim=start={self._opened_at:.6f},{count}"
        start = self.start_ms - shift
        hold = f"asetpts='max(PTS,{_secs(self.hold_ms - shift)}/TB)'," if self.hold_ms is not None else ""
        until = f"asetpts='min(PTS,{(start + length) // 1000 + 2}/TB)'"
        # By time, with room for a container's rounding, and then by samples.
        cut = f"atrim=start={_secs(start)}:end={_secs(start + length + 20)},{at_most(length)}"
        return f"{count}{hold}{clock},{until},{GAP_FILL},{cut},asetpts='PTS-{_secs(start)}/TB'"

    def _from_silence(self, length: int, written: str) -> str:
        """The chain of a run that starts before the audio does: the output's time 0 becomes the
        timestamp 0, and ``aresample`` fills from there (``first_pts``).

        It does so again whenever ffmpeg rebuilds the filter graph, on a change of the sample rate.
        So only the graph that gets the first frame that decodes counts from ``zero``. A later one,
        which may begin at the same timestamp (``_told_apart``), counts from its own first frame, and
        nothing is before that. It cannot tell where a clip ends, so what the file's timestamps put
        after that is left out of it. The first graph keeps such frames: they mark the end of a gap.

        It looks at the decoder's frames, before ``written``, as ``media.start`` does: a resampler keeps
        a few samples back, and of a short first frame all of them."""
        assert self.zero is not None and self.first is not None
        first_by = f"{self.first + _WITHIN:.6f}"
        zero = self.zero + (self.start_ms or 0) / 1000
        ends = ""
        if self.end_ms is not None and self.plain:
            end = self.zero + self.end_ms / 1000 + 0.02
            ends = f"aselect='if(n,0,st(0,lt(t,{first_by})));ld(0)+lt(t,{end:.6f})',"
        late = f"+if(lt(PTS*TB,{self.settled - _WITHIN:.6f}),{self.behind:.6f}/TB,0)" if self.behind else ""
        stamp = f"st(1,PTS-if(gt(PTS*TB,{_AGAIN // 2}),{_AGAIN}/TB,0){late})"
        begins = f"if(N,0,st(0,if(lt(PTS*TB,{first_by}),{zero:.6f},ld(1)*TB)))"
        count = f"asetpts='{stamp};{begins};round(ld(1)-ld(0)/TB)'"
        clock = _clock(longest_gap(self.container), flat=self.flat)
        until = f"asetpts='min(PTS,{length // 1000 + 2}/TB)'"
        return f"{ends}{count},{clock},{written}{until},{GAP_FILL}:first_pts=0,{at_most(length)}"

    def packet_filter(self) -> tuple[str, ...]:
        """For an output without timestamps of its own: a rebuilt graph that counts from 0 again
        must not send those of the packets back."""
        return ("-bsf:a", END_TO_END) if self.first is not None else ()


def _told_apart(first: float) -> str:
    """The filter over the packets that moves on those after the clock went back to ``first``.
    It is not started again when the format changes, as the filters after the decoder are."""
    by = f"{first + _WITHIN:.6f}"
    back = f"if(gt(PTS*TB,{by}),st(0,1),if(ld(0),st(1,{_AGAIN}/TB)))"
    return f"setts=pts='if(eq(PTS,NOPTS),PTS,{back};PTS+ld(1))'"


def at_most(longest_ms: int) -> str:
    """The filter that stops a run after ``longest_ms`` of samples."""
    return f"atrim=duration={_secs(longest_ms)}"


def converted(rate: int, channels: int, sample_fmt: str) -> str:
    """The filter that converts to the output's format before the gaps are filled (as ffmpeg
    would at the end, byte for byte): the silence of a gap then takes several times less
    memory."""
    layout = {1: ":ochl=mono", 2: ":ochl=stereo"}.get(channels, "")
    return f"aresample=osr={int(rate)}{layout}:osf={sample_fmt}"

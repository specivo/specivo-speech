"""Conversion options: the presets, the options, and the rules that combine them.

Shared by the API (which refuses a bad request with 422) and the media worker (which
runs the stored request and refuses one it cannot run). Values only: no tool, no I/O.

Presets and what they write:

- ``playback``: Opus at 32 kbit/s per channel, 48 kHz, mono, in WebM (``container``:
  ``webm``, the default) or Ogg (``ogg``). Small, royalty-free, good for speech.
- ``playback-aac``: AAC-LC at 64 kbit/s per channel, 44.1 kHz, mono, in M4A with the
  index at the front (plays everywhere).
- ``recognition``: FLAC, 16 kHz, mono, 16 bit: what the recognisers get.
- ``archive``: FLAC at the source's sample rate (at most 192 kHz; 48 kHz when the
  source does not state one) with the source's channels (at most 8).

Instead of a preset, ``format`` (added in 0.4.0) names a codec and, when wanted, its container,
sample rate and bit rate (``core.output_formats``): exactly one of the two.

Options: ``stream`` (which audio stream, from 0), ``channels`` (``mono``, ``keep``,
``split``: one mono file per channel; it decides how many channels an output has, also with a
``format``, which has no channel count of its own), ``loudness`` (``none``, ``speech``: EBU R128 to
about -16 LUFS, playback presets and lossy formats only), ``start_ms`` and ``end_ms`` (a clip).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from specivo_speech.core import output_formats
from specivo_speech.core.output_formats import CODECS, CUSTOM, Codec, CustomFormat, FormatContainer


class Preset(StrEnum):
    PLAYBACK = "playback"
    PLAYBACK_AAC = "playback-aac"
    RECOGNITION = "recognition"
    ARCHIVE = "archive"


class Container(StrEnum):
    WEBM = "webm"
    OGG = "ogg"


class Channels(StrEnum):
    MONO = "mono"
    KEEP = "keep"
    SPLIT = "split"


class Loudness(StrEnum):
    NONE = "none"
    SPEECH = "speech"


PLAYBACK_PRESETS = frozenset({Preset.PLAYBACK, Preset.PLAYBACK_AAC})
DEFAULT_CONTAINER = Container.WEBM
# The most audio streams a file may have (``MEDIA_MAX_STREAMS`` caps it further).
MAX_STREAM_INDEX = 255
# ``split`` writes one file per channel, at most this many.
MAX_SPLIT_CHANNELS = 8
# Containers whose duration ffprobe estimates from a bit rate when the file has no
# index or header that states it (raw AAC, MP3 without a Xing or VBRI header, ...).
ESTIMATED_DURATION_CONTAINERS = ("aac", "mp3", "mpegts", "amr")

# The shortest clip.
MIN_CLIP_MS = 100
# The latest a clip may start or end: longer than any deployment accepts.
MAX_CLIP_MS = 7 * 24 * 3600 * 1000


# What each preset needs of ffmpeg: its encoder, and the muxer of its file (``playback``: of
# the container asked for). A media worker looks for them at its start (``media.encoders``)
# and records in ``workers.encoders`` the encoders it has and, as ``-<name>``, each of these
# muxers it lacks; a preset a live media worker cannot write is unavailable
# (``preset_unavailable``). Recording what is missing keeps the rows of workers that never
# looked for muxers right as they are: nothing is known to be missing there.
PRESET_ENCODERS: dict[Preset, str] = {
    Preset.PLAYBACK: "libopus",
    Preset.PLAYBACK_AAC: "aac",
    Preset.RECOGNITION: "flac",
    Preset.ARCHIVE: "flac",
}
ENCODERS = frozenset(PRESET_ENCODERS.values()) | output_formats.ENCODERS
_PRESET_MUXERS: dict[Preset, str] = {
    Preset.PLAYBACK_AAC: "mp4",
    Preset.RECOGNITION: "flac",
    Preset.ARCHIVE: "flac",
}
MUXERS = frozenset({*_PRESET_MUXERS.values(), *(str(c) for c in Container)}) | output_formats.MUXERS
_NO_MUXER = "-"
# A worker that runs the outputs added in 0.4.0 says so in its list: a custom ``format``, and an
# edit of one output per channel (``core.edits``). One of an older release may have every encoder
# for them, but does not know the options and would fail the job.
TAKES_OUTPUTS = "+outputs"
_NOT_ENCODERS = (_NO_MUXER, "+")


def muxer_of(preset: Preset, container: Container | None = None) -> str:
    """The ffmpeg muxer a preset writes with (``container``: of ``playback``)."""
    return _PRESET_MUXERS.get(preset) or str(container or DEFAULT_CONTAINER)


def no_muxer(muxer: str) -> str:
    """How a worker's list says that its ffmpeg lacks ``muxer``."""
    return f"{_NO_MUXER}{muxer}"


def encoders_only(found: Iterable[str]) -> list[str]:
    """A worker's list without what it says about muxers and outputs."""
    return [name for name in found if not name.startswith(_NOT_ENCODERS)]


def can_write(found: Collection[str], preset: Preset, container: Container | None = None) -> bool:
    """Whether the ffmpeg that a worker's list describes can write the preset."""
    return PRESET_ENCODERS[preset] in found and no_muxer(muxer_of(preset, container)) not in found


def can_write_format(found: Collection[str], fmt: CustomFormat) -> bool:
    """The same of a custom format."""
    return TAKES_OUTPUTS in found and fmt.encoder in found and no_muxer(fmt.muxer) not in found


class Availability(StrEnum):
    """Whether the media workers can write a preset: ``available`` (every live media
    worker that checked has its encoder and its muxer), ``unavailable`` (one lacks one), or
    ``unknown`` (no live media worker has checked: a job waits for one)."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


Reports = Iterable[Collection[str] | None]


def _on_every_worker(reports: Reports, writes: Callable[[Collection[str]], bool]) -> Availability:
    """From the live media workers' lists (None: a worker that did not check, which is left
    out). Any media worker may claim a job, so what it writes is available only when **every**
    worker that checked can write it."""
    known = [r for r in reports if r is not None]
    if not known:
        return Availability.UNKNOWN
    return Availability.AVAILABLE if all(writes(r) for r in known) else Availability.UNAVAILABLE


def available(reports: Reports, preset: Preset, container: Container | None = None) -> Availability:
    """A preset's availability."""
    return _on_every_worker(reports, lambda found: can_write(found, preset, container))


def format_available(reports: Reports, fmt: CustomFormat) -> Availability:
    """A custom format's availability."""
    return _on_every_worker(reports, lambda found: can_write_format(found, fmt))


def writable(reports: Reports, options: Options) -> Availability:
    """What a request writes: its preset or its custom format."""
    if options.format is not None:
        return format_available(reports, options.format)
    return available(reports, options.preset or Preset.ARCHIVE, options.container)


def split_edits(reports: Reports) -> Availability:
    """Whether the media workers run an edit with ``channels: split`` (added in 0.4.0), in any
    format. A split conversion is older than that: every worker runs it."""
    return _on_every_worker(reports, lambda found: TAKES_OUTPUTS in found)


FormatKey = tuple[Codec, FormatContainer]


def format_availability(reports: Reports) -> dict[FormatKey, Availability]:
    """Every custom format's, by codec and container (``GET /v1/capabilities``)."""
    seen = list(reports)
    keys = [(codec, container) for codec, spec in CODECS.items() for container in spec.containers]
    return {key: format_available(seen, CustomFormat(*key, sample_rate=None, bitrate_kbps=None)) for key in keys}


def availability(reports: Reports) -> dict[Preset, Availability]:
    """``available`` of each preset, in its default container."""
    known = list(reports)
    return {preset: available(known, preset) for preset in Preset}


# -- what a probe already tells -----------------------------------------------------


@dataclass(frozen=True)
class KnownMedia:
    """What a file's probe tells about the stream and clip a request names: the number
    of audio streams, and the duration when it is exact (audio only, stated, not
    estimated from a bit rate). None: not known, so not checked. The API builds it from
    a file's stored ``media``, the media worker from its fresh probe; both check with
    ``source_problems``.

    ``duration_ms`` is what the file counts as, also when it is not exact by its container: a
    worker stores the duration of such a file only once it measured it."""

    audio_streams: int | None = None
    exact_duration_ms: int | None = None
    duration_ms: int | None = None

    @classmethod
    def of_json(cls, media: Mapping[str, Any] | None) -> KnownMedia:
        """From a file's stored probe (``files.media``; None: never probed)."""
        media = media or {}
        streams = media.get("audio_streams")
        duration = media.get("duration_ms")
        known = duration if isinstance(duration, int) and not isinstance(duration, bool) else None
        exact = not media.get("has_video") and media.get("container") not in ESTIMATED_DURATION_CONTAINERS
        return cls(
            audio_streams=len(streams) if isinstance(streams, list) else None,
            exact_duration_ms=known if exact else None,
            duration_ms=known,
        )


@dataclass(frozen=True)
class SourceProblem:
    """A request that the file cannot serve: the request's field, the job's error code
    (``core.errors.MEDIA_REFUSALS``) and a message for a client."""

    field: str
    code: str
    message: str


def source_problems(known: KnownMedia, stream: int, start_ms: int | None = None) -> list[SourceProblem]:
    """The stream exists (``stream_not_found``) and a clip starts inside an audio-only
    recording of exact length (``clip_out_of_range``); what is not known is not checked."""
    problems: list[SourceProblem] = []
    if known.audio_streams is not None and stream >= known.audio_streams:
        message = f"The file has {known.audio_streams} audio stream(s), counted from 0."
        problems.append(SourceProblem("stream", "stream_not_found", message))
    duration = known.exact_duration_ms
    if duration is not None and start_ms is not None and start_ms >= duration:
        message = f"The recording is {duration} ms long; start before its end."
        problems.append(SourceProblem("start_ms", "clip_out_of_range", message))
    return problems


def default_channels(preset: Preset | None) -> Channels:
    """``keep`` for the archive, ``mono`` for every other preset and a custom format."""
    return Channels.KEEP if preset == Preset.ARCHIVE else Channels.MONO


@dataclass(frozen=True)
class Options:
    """A conversion as it runs: every default filled in. Either ``preset`` or ``format``."""

    preset: Preset | None
    container: Container | None = None
    channels: Channels = Channels.MONO
    loudness: Loudness = Loudness.NONE
    stream: int = 0
    start_ms: int | None = None
    end_ms: int | None = None
    format: CustomFormat | None = None

    @property
    def keeps_up_to(self) -> int:
        """``keep``: the most channels of one output. A lossless one keeps them all."""
        lossless = self.preset == Preset.ARCHIVE or (self.format is not None and not self.format.lossy)
        return MAX_SPLIT_CHANNELS if lossless else 2

    @property
    def clipped(self) -> bool:
        return self.start_ms is not None or self.end_ms is not None

    def to_json(self) -> dict[str, Any]:
        # A worker of an older release does not know ``custom`` and refuses the job.
        custom = {"format": self.format.to_json()} if self.format is not None else {}
        return custom | {
            "preset": str(self.preset) if self.preset is not None else CUSTOM,
            "container": str(self.container) if self.container is not None else None,
            "channels": str(self.channels),
            "loudness": str(self.loudness),
            "stream": self.stream,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
        }


class InvalidOptions(ValueError):
    """The options break a rule: ``problems`` holds ``(field, message)`` pairs."""

    def __init__(self, problems: list[tuple[str, str]]) -> None:
        super().__init__("; ".join(f"{field}: {message}" for field, message in problems))
        self.problems = problems


def _enum[E: StrEnum](kind: type[E], value: object, field: str, problems: list[tuple[str, str]]) -> E | None:
    try:
        return kind(str(value))
    except ValueError:
        problems.append((field, f"One of {', '.join(v.value for v in kind)}."))
        return None


def _int(value: object, field: str, low: int, high: int, problems: list[tuple[str, str]]) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        problems.append((field, f"An integer from {low} to {high}."))
        return None
    return value


def _combination(options: Options, problems: list[tuple[str, str]]) -> None:
    """The rules between fields."""
    preset = options.preset
    if options.container is not None and preset != Preset.PLAYBACK:
        problems.append(("container", CONTAINER_MESSAGE))
    lossy = options.format.lossy if options.format is not None else preset in PLAYBACK_PRESETS
    if options.loudness == Loudness.SPEECH and not lossy:
        problems.append(("loudness", "`speech` is for the playback presets and lossy formats only."))
    if options.channels == Channels.KEEP and preset == Preset.RECOGNITION:
        problems.append(("channels", "Recognition audio is mono: `mono` or `split`."))
    start, end = options.start_ms or 0, options.end_ms
    if end is not None and end - start < MIN_CLIP_MS:
        problems.append(("end_ms", f"At least {MIN_CLIP_MS} ms after `start_ms`."))


CONTAINER_MESSAGE = "Only the `playback` preset has a choice of container; a custom format names it in `format`."
ONE_OF_THE_TWO = "Either a preset or a `format`, not both."


def _preset_or_format(given: dict[str, Any], problems: list[tuple[str, str]]) -> tuple[Preset | None, Any]:
    preset = given.get("preset")
    if given.get("format") is None and preset is None:
        problems.append(("preset", "Required: a preset, or a `format` instead of one."))
        return None, None
    if given.get("format") is None:
        return _enum(Preset, preset, "preset", problems), None
    if preset not in (None, CUSTOM):
        problems.append(("format", ONE_OF_THE_TWO))
    return None, output_formats.parse(given["format"], "format", problems)


def parse(given: dict[str, Any]) -> Options:
    """The options of a request (``request.conversion`` of a job, or the API body as
    plain values) with the defaults filled in; ``InvalidOptions`` lists every problem.
    Unknown keys are ignored (the API refuses them before this)."""
    problems: list[tuple[str, str]] = []
    preset, fmt = _preset_or_format(given, problems)
    container = _enum(Container, given["container"], "container", problems) if given.get("container") else None
    channels = _enum(Channels, given["channels"], "channels", problems) if given.get("channels") else None
    loudness = _enum(Loudness, given.get("loudness") or Loudness.NONE, "loudness", problems)
    stream = _int(given.get("stream", 0), "stream", 0, MAX_STREAM_INDEX, problems)
    start = _int(given.get("start_ms"), "start_ms", 0, MAX_CLIP_MS, problems)
    end = _int(given.get("end_ms"), "end_ms", 1, MAX_CLIP_MS, problems)
    if problems or loudness is None:
        raise InvalidOptions(problems)
    if preset == Preset.PLAYBACK and container is None:
        container = DEFAULT_CONTAINER
    options = Options(
        preset=preset,
        container=container,
        channels=channels or default_channels(preset),
        loudness=loudness,
        stream=stream or 0,
        start_ms=start,
        end_ms=end,
        format=fmt,
    )
    _combination(options, problems)
    if problems:
        raise InvalidOptions(problems)
    return options

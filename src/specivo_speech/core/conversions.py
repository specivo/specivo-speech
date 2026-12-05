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

Options: ``stream`` (which audio stream, from 0), ``channels`` (``mono``, ``keep``,
``split``: one mono file per channel), ``loudness`` (``none``, ``speech``: EBU R128 to
about -16 LUFS, playback presets only), ``start_ms`` and ``end_ms`` (a clip).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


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
# The shortest clip.
# Containers whose duration ffprobe estimates from a bit rate when the file has no
# index or header that states it (raw AAC, MP3 without a Xing or VBRI header, ...).
ESTIMATED_DURATION_CONTAINERS = ("aac", "mp3", "mpegts", "amr")

MIN_CLIP_MS = 100
# The latest a clip may start or end: longer than any deployment accepts.
MAX_CLIP_MS = 7 * 24 * 3600 * 1000


# The ffmpeg encoder each preset writes with. A media worker looks for these at its
# start (``ffmpeg -encoders``) and records the ones it has (``workers.encoders``); a
# preset whose encoder a live media worker lacks is unavailable (``preset_unavailable``).
PRESET_ENCODERS: dict[Preset, str] = {
    Preset.PLAYBACK: "libopus",
    Preset.PLAYBACK_AAC: "aac",
    Preset.RECOGNITION: "flac",
    Preset.ARCHIVE: "flac",
}
ENCODERS = frozenset(PRESET_ENCODERS.values())


class Availability(StrEnum):
    """Whether the media workers can write a preset: ``available`` (every live media
    worker that checked has its encoder), ``unavailable`` (one of them lacks it), or
    ``unknown`` (no live media worker has checked: a job waits for one)."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


def availability(reports: Iterable[Iterable[str] | None]) -> dict[Preset, Availability]:
    """Each preset's availability from the live media workers' encoder lists (None: a
    worker that did not check, which is left out). Any media worker may claim a job, so
    a preset is available only when **every** worker that checked has its encoder."""
    known = [frozenset(r) for r in reports if r is not None]
    if not known:
        return dict.fromkeys(Preset, Availability.UNKNOWN)
    common = frozenset.intersection(*known)
    return {
        preset: Availability.AVAILABLE if encoder in common else Availability.UNAVAILABLE
        for preset, encoder in PRESET_ENCODERS.items()
    }


# -- what a probe already tells -----------------------------------------------------


@dataclass(frozen=True)
class KnownMedia:
    """What a file's probe tells about the stream and clip a request names: the number
    of audio streams, and the duration when it is exact (audio only, stated, not
    estimated from a bit rate). None: not known, so not checked. The API builds it from
    a file's stored ``media``, the media worker from its fresh probe; both check with
    ``source_problems``."""

    audio_streams: int | None = None
    exact_duration_ms: int | None = None

    @classmethod
    def of_json(cls, media: Mapping[str, Any] | None) -> KnownMedia:
        """From a file's stored probe (``files.media``; None: never probed)."""
        media = media or {}
        streams = media.get("audio_streams")
        duration = media.get("duration_ms")
        exact = (
            isinstance(duration, int)
            and not isinstance(duration, bool)
            and not media.get("has_video")
            and media.get("container") not in ESTIMATED_DURATION_CONTAINERS
        )
        return cls(
            audio_streams=len(streams) if isinstance(streams, list) else None,
            exact_duration_ms=duration if exact else None,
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


def default_channels(preset: Preset) -> Channels:
    """``keep`` for the archive, ``mono`` for every other preset."""
    return Channels.KEEP if preset == Preset.ARCHIVE else Channels.MONO


@dataclass(frozen=True)
class Options:
    """A conversion as it runs: every default filled in."""

    preset: Preset
    container: Container | None = None
    channels: Channels = Channels.MONO
    loudness: Loudness = Loudness.NONE
    stream: int = 0
    start_ms: int | None = None
    end_ms: int | None = None

    @property
    def clipped(self) -> bool:
        return self.start_ms is not None or self.end_ms is not None

    def to_json(self) -> dict[str, Any]:
        return {
            "preset": str(self.preset),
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
        problems.append(("container", "Only the `playback` preset has a choice of container."))
    if options.loudness == Loudness.SPEECH and preset not in PLAYBACK_PRESETS:
        problems.append(("loudness", "`speech` is for the playback presets only."))
    if options.channels == Channels.KEEP and preset == Preset.RECOGNITION:
        problems.append(("channels", "Recognition audio is mono: `mono` or `split`."))
    start, end = options.start_ms or 0, options.end_ms
    if end is not None and end - start < MIN_CLIP_MS:
        problems.append(("end_ms", f"At least {MIN_CLIP_MS} ms after `start_ms`."))


def parse(given: dict[str, Any]) -> Options:
    """The options of a request (``request.conversion`` of a job, or the API body as
    plain values) with the defaults filled in; ``InvalidOptions`` lists every problem.
    Unknown keys are ignored (the API refuses them before this)."""
    problems: list[tuple[str, str]] = []
    preset = _enum(Preset, given.get("preset"), "preset", problems)
    container = _enum(Container, given["container"], "container", problems) if given.get("container") else None
    channels = _enum(Channels, given["channels"], "channels", problems) if given.get("channels") else None
    loudness = _enum(Loudness, given.get("loudness") or Loudness.NONE, "loudness", problems)
    stream = _int(given.get("stream", 0), "stream", 0, MAX_STREAM_INDEX, problems)
    start = _int(given.get("start_ms"), "start_ms", 0, MAX_CLIP_MS, problems)
    end = _int(given.get("end_ms"), "end_ms", 1, MAX_CLIP_MS, problems)
    if problems or preset is None or loudness is None:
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
    )
    _combination(options, problems)
    if problems:
        raise InvalidOptions(problems)
    return options

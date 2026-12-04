"""Exports of a version 1 transcript: WebVTT, SubRip and plain text.

Derived on request, never stored. They lose information: per-segment language,
confidence, words, stage records and warnings are not in them (a consumer that needs
them reads the JSON).

- **Cues** (VTT, SRT): one per segment, split by ``transcript.cues``. In VTT and SRT a
  cue of more than half of ``max_line_chars`` is shown on two lines, broken at the
  space nearest the middle.
- **Speakers** (default: shown when the transcript has speakers): the speaker's label
  (``Speaker 1``). VTT: a voice span on every cue, ``<v Speaker 1>text</v>``. SRT: a
  ``Speaker 1: `` prefix on every cue that has a speaker (a cue read alone still says
  who speaks; subtitle importers take a ``Name:`` prefix as the speaker). Text: one
  paragraph per speaker turn, ``[00:00:15] Speaker 1: text``.
- **Escaping:** VTT and SRT write ``&``, ``<`` and ``>`` as ``&amp;``, ``&lt;``,
  ``&gt;`` (so text never reads as a tag or as ``-->``); SRT also writes ``{`` before a
  backslash as ``&#123;`` (not an override). Plain text is written as it is.
- **Plain text:** a paragraph is a speaker turn (consecutive segments of one speaker),
  broken at a segment boundary once it passes ``PARAGRAPH_CHARS``. With timestamps a
  paragraph with a speaker starts ``[hh:mm:ss] Label: ``; one without a speaker has the
  time on a line of its own above it. Paragraphs are separated by a blank line.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass

from specivo_speech.transcript import v1
from specivo_speech.transcript.cues import Cue, Limits, cues

# A plain-text paragraph is closed at the next segment boundary after this many characters.
PARAGRAPH_CHARS = 2000


@dataclass(frozen=True)
class Options:
    """``speakers``: None shows them when the transcript has any."""

    speakers: bool | None = None
    timestamps: bool = True
    max_cue_ms: int = 7000
    max_line_chars: int = 84

    @property
    def limits(self) -> Limits:
        return Limits(max_cue_ms=self.max_cue_ms, max_line_chars=self.max_line_chars)


@dataclass(frozen=True)
class View:
    """What an export reads: the segments to write (all, or those of a time range) and
    the transcript's speakers."""

    segments: Sequence[v1.Segment]
    speakers: Sequence[v1.Speaker] = ()

    @classmethod
    def of(cls, doc: v1.Transcript) -> View:
        return cls(doc.segments, doc.speakers)


@dataclass(frozen=True)
class Export:
    media_type: str
    render: Callable[[View, Options], str]


def _labels(doc: View, options: Options) -> dict[str, str]:
    """Speaker id to label, empty when speakers are not shown."""
    show = options.speakers if options.speakers is not None else bool(doc.speakers)
    return {s.id: s.label for s in doc.speakers} if show else {}


def _label(cue_speaker: str | None, labels: dict[str, str]) -> str | None:
    return labels.get(cue_speaker) if cue_speaker else None


# -- times -----------------------------------------------------------------------------


def _clock(ms: int) -> tuple[int, int, int, int]:
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return hours, minutes, seconds, millis


def vtt_time(ms: int) -> str:
    h, m, s, f = _clock(ms)
    return f"{h:02d}:{m:02d}:{s:02d}.{f:03d}"


def srt_time(ms: int) -> str:
    h, m, s, f = _clock(ms)
    return f"{h:02d}:{m:02d}:{s:02d},{f:03d}"


def txt_time(ms: int) -> str:
    h, m, s, _ = _clock(ms)
    return f"[{h:02d}:{m:02d}:{s:02d}]"


# -- cue text --------------------------------------------------------------------------


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _escape_srt(text: str) -> str:
    return _escape(text).replace("{\\", "&#123;\\")


def two_lines(text: str, max_line_chars: int) -> str:
    """``text`` broken at the space nearest its middle when it is longer than half the
    limit (text without spaces stays on one line)."""
    if len(text) <= max_line_chars // 2:
        return text
    middle = len(text) // 2
    spaces = [i for i, ch in enumerate(text) if ch == " "]
    if not spaces:
        return text
    at = min(spaces, key=lambda i: (abs(i - middle), i))
    return f"{text[:at]}\n{text[at + 1 :]}"


# -- formats ---------------------------------------------------------------------------


def to_vtt(doc: View, options: Options) -> str:
    labels = _labels(doc, options)
    blocks = ["WEBVTT"]
    for cue in cues(doc.segments, options.limits):
        body = _escape(two_lines(cue.text, options.max_line_chars))
        if label := _label(cue.speaker, labels):
            body = f"<v {_escape(label)}>{body}</v>"
        blocks.append(f"{vtt_time(cue.start_ms)} --> {vtt_time(cue.end_ms)}\n{body}")
    return "\n\n".join(blocks) + "\n"


def to_srt(doc: View, options: Options) -> str:
    labels = _labels(doc, options)
    blocks = []
    for number, cue in enumerate(cues(doc.segments, options.limits), start=1):
        body = _escape_srt(two_lines(cue.text, options.max_line_chars))
        if label := _label(cue.speaker, labels):
            body = f"{_escape_srt(label)}: {body}"
        blocks.append(f"{number}\n{srt_time(cue.start_ms)} --> {srt_time(cue.end_ms)}\n{body}")
    return "\n\n".join(blocks) + "\n" if blocks else ""


@dataclass
class _Paragraph:
    start_ms: int
    speaker: str | None
    texts: list[str]

    @property
    def size(self) -> int:
        return sum(len(t) + 1 for t in self.texts)


def paragraphs(doc: View, options: Options) -> Iterator[_Paragraph]:
    """Speaker turns of the segments, each closed after ``PARAGRAPH_CHARS``."""
    labels = _labels(doc, options)
    current: _Paragraph | None = None
    for segment in doc.segments:
        if not segment.text:
            continue
        label = _label(segment.speaker, labels)
        if current is not None and current.speaker == label and current.size < PARAGRAPH_CHARS:
            current.texts.append(segment.text)
            continue
        if current is not None:
            yield current
        current = _Paragraph(segment.start_ms, label, [segment.text])
    if current is not None:
        yield current


def _paragraph(p: _Paragraph, timestamps: bool) -> str:
    text = " ".join(p.texts)
    head = f"{p.speaker}: " if p.speaker else ""
    if not timestamps:
        return head + text
    if p.speaker:
        return f"{txt_time(p.start_ms)} {head}{text}"
    return f"{txt_time(p.start_ms)}\n{text}"


def to_txt(doc: View, options: Options) -> str:
    out = [_paragraph(p, options.timestamps) for p in paragraphs(doc, options)]
    return "\n\n".join(out) + "\n" if out else ""


EXPORTS: dict[str, Export] = {
    "vtt": Export("text/vtt; charset=utf-8", to_vtt),
    "srt": Export("application/x-subrip; charset=utf-8", to_srt),
    "txt": Export("text/plain; charset=utf-8", to_txt),
}


def export_cues(doc: View, options: Options) -> Sequence[Cue]:
    """The cues VTT and SRT write (for checks)."""
    return cues(doc.segments, options.limits)

"""Build a version 1 transcript document from what the pipeline produced.

Input: the final segments (``pipeline.assemble``), the chunks and what each chunk was
recognised as, the job's stage records and the warnings of the run. Only what is known
goes in: ``confidence`` stays null when the recogniser gives none, ``words`` stay null
when no stage timed them (with ``word_timings`` saying why), speakers come from the
diarization, a stage's model ids, library, device and status from its record. The
worker writes the document once; nothing converts it later.

Rules applied here (the model's validator checks them again):

- Text is NFC with single spaces, without control characters or bidirectional
  embedding, override and isolate marks (joiners stay); a segment without text is left
  out.
- Segments are sorted by start; ``end_ms`` is above ``start_ms`` (a segment of no length
  gets 1 ms); words are clamped into their segment and sorted.
- Speaker ids are renumbered ``S1``, ``S2``, ... in order of first speech.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from specivo_speech.pipeline import records as rec
from specivo_speech.pipeline.records import StageRecord
from specivo_speech.stages.types import Chunk, RecognizedChunk, RecSegment
from specivo_speech.transcript import v1

# How many sample ranges a speaker gets, and how long each is at most.
SAMPLE_RANGES = 3
SAMPLE_MAX_MS = 10_000
# A segment whose confidence is below this is flagged ``low_confidence``.
LOW_CONFIDENCE = 0.5

_SPACES = re.compile(r"\s+")
# Control characters (whitespace among them becomes a space first) and the bidirectional
# embedding, override and isolate marks; zero-width joiners and non-joiners stay (some
# scripts need them).
_REMOVED = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")

# A stage record's reason as the transcript states it.
_REASONS = {
    rec.IN_RECOGNITION: "native",
    rec.NOT_REQUESTED: "not_requested",
    rec.NOT_NEEDED: "not_needed",
    rec.UNAVAILABLE: "no_model",
    rec.FAILED: "failed",
}
# Warnings of the alignment stage that mean "no model for the language".
_NO_ALIGNER = frozenset({"alignment_unavailable", "word_timings_unavailable"})


@dataclass(frozen=True)
class Run:
    """What the worker knows about the run besides the pipeline's output."""

    transcript_id: uuid.UUID
    job_id: uuid.UUID
    file_id: uuid.UUID
    created_at: datetime
    request: dict[str, Any]  # the job's effective transcription settings
    word_timings: str  # required, preferred, off
    duration_ms: int | None = None
    channels: int | None = None
    devices: Mapping[str, str] = field(default_factory=dict)  # stage to device, for the stages that ran here
    client_ref: str | None = None
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class Output:
    """The pipeline's result as the transcript needs it."""

    segments: Sequence[RecSegment]
    chunks: Sequence[Chunk] = ()
    recognized: Sequence[RecognizedChunk] = ()
    records: Sequence[StageRecord] = ()
    warnings: Sequence[Mapping[str, Any]] = ()
    # Fields of a stage's transcript record besides its stage record (``language_id``:
    # ``candidates``, ``detected``), by stage.
    stage_fields: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


def build(run: Run, output: Output) -> dict[str, Any]:
    """The transcript document (JSON-ready), validated by its model as it is built."""
    records = {r.stage: r for r in output.records}
    context = _Context.of(run, output, records)
    segments = _segments(output, context)
    document = v1.Transcript(
        format=v1.FORMAT,
        version=v1.VERSION,
        id=run.transcript_id,
        job_id=run.job_id,
        created_at=run.created_at,
        complete=True,
        client_ref=run.client_ref,
        metadata=run.metadata,
        source=v1.Source(
            file_id=run.file_id,
            duration_ms=run.duration_ms,
            **({"channels": run.channels} if run.channels else {}),
            timeline=v1.Timeline(file_id=run.file_id, edit_id=None, derived_from=None),
        ),
        request=run.request,
        languages=_languages(segments),
        stages=[_stage(r, run, segments, output) for r in output.records],
        speakers=_speakers(segments),
        segments=segments,
        warnings=_warnings(output.warnings, segments),
        stats=_stats(segments),
    )
    return document.model_dump(mode="json", exclude_unset=True)


# -- segments ------------------------------------------------------------------


@dataclass(frozen=True)
class _Context:
    run: Run
    chunks: Mapping[int, Chunk]
    chunk_languages: Mapping[int, str | None]
    no_aligner: _NoAligner  # which segments without words are "unavailable" (else "failed")

    @classmethod
    def of(cls, run: Run, output: Output, records: Mapping[str, StageRecord]) -> _Context:
        chunks = {c.index: c for c in output.chunks}
        languages: dict[int, str | None] = {c.index: c.language for c in output.chunks}
        languages.update({c.chunk_index: c.language or languages.get(c.chunk_index) for c in output.recognized})
        return cls(run, chunks, languages, _NoAligner.of(records.get("alignment"), output.warnings))


@dataclass(frozen=True)
class _NoAligner:
    """Where no aligner exists: everywhere (no alignment stage, or it had no model), or
    for the languages a warning names (a warning without a language: every language)."""

    everywhere: bool
    languages: frozenset[str]

    @classmethod
    def of(cls, alignment: StageRecord | None, warnings: Sequence[Mapping[str, Any]]) -> _NoAligner:
        named = [w.get("language") for w in warnings if w.get("code") in _NO_ALIGNER]
        missing = alignment is None or (alignment.status == "skipped" and alignment.reason == rec.UNAVAILABLE)
        return cls(missing or any(not lang for lang in named), frozenset(str(lang) for lang in named if lang))

    def word_timings(self, language: str | None) -> v1.WordTimings:
        """A segment without words: ``unavailable`` without an aligner, else ``failed``."""
        return "unavailable" if self.everywhere or language in self.languages else "failed"


def clean(text: str) -> str:
    """NFC with single spaces, trimmed, without control characters or bidirectional
    controls."""
    return _REMOVED.sub("", _SPACES.sub(" ", unicodedata.normalize("NFC", text))).strip()


def _segments(output: Output, context: _Context) -> list[v1.Segment]:
    spoken = sorted((s for s in output.segments if clean(s.text)), key=lambda s: (s.start_ms, s.end_ms))
    speaker_ids = _speaker_ids(spoken)
    segments = [_segment(i, s, context, speaker_ids) for i, s in enumerate(spoken)]
    overlapping = _overlapping(segments)
    for segment in segments:
        if segment.id in overlapping:
            segment.flags.append("overlap")
    return segments


def _speaker_ids(segments: Iterable[RecSegment]) -> dict[str, str]:
    """Diarization labels to ``S1``, ``S2``, ... in order of first speech."""
    ids: dict[str, str] = {}
    for seg in segments:
        if seg.speaker and seg.speaker not in ids:
            ids[seg.speaker] = f"S{len(ids) + 1}"
    return ids


def _segment(index: int, seg: RecSegment, context: _Context, speaker_ids: Mapping[str, str]) -> v1.Segment:
    start = seg.start_ms
    end = max(seg.end_ms, start + 1)
    words = _words(seg, start, end) if context.run.word_timings != "off" else None
    return v1.Segment(
        id=index,
        start_ms=start,
        end_ms=end,
        speaker=speaker_ids.get(seg.speaker or ""),
        language=seg.language or context.chunk_languages.get(seg.chunk_index),
        text=clean(seg.text),
        text_raw=clean(seg.text_raw) or None if seg.text_raw is not None else None,
        confidence=seg.confidence,
        words=words,
        word_timings=_word_timings(words, seg, context),
        flags=_flags(seg, context),
    )


def _words(seg: RecSegment, start: int, end: int) -> list[v1.Word] | None:
    if not seg.words:
        return None
    words, floor = [], start
    for w in sorted(seg.words, key=lambda w: w.start_ms):
        w_start = min(max(w.start_ms, floor), end)
        conf = None if w.conf is None else round(min(max(w.conf, 0.0), 1.0), 4)
        words.append(v1.Word(w=clean(w.w), start_ms=w_start, end_ms=min(max(w.end_ms, w_start), end), conf=conf))
        floor = w_start
    return words


def _word_timings(words: list[v1.Word] | None, seg: RecSegment, context: _Context) -> v1.WordTimings:
    if context.run.word_timings == "off":
        return "not_requested"
    if words:
        return seg.word_source or "aligned"
    return context.no_aligner.word_timings(seg.language or context.chunk_languages.get(seg.chunk_index))


def _flags(seg: RecSegment, context: _Context) -> list[str]:
    flags = []
    chunk = context.chunks.get(seg.chunk_index)
    if chunk is not None and chunk.forced_cut and seg.end_ms >= chunk.end_ms:
        flags.append("forced_cut")
    if seg.confidence is not None and seg.confidence < LOW_CONFIDENCE:
        flags.append("low_confidence")
    return flags


def _overlapping(segments: Sequence[v1.Segment]) -> set[int]:
    """Ids of segments that overlap a segment of another speaker (both diarized)."""
    found: set[int] = set()
    active: list[v1.Segment] = []
    for segment in segments:
        active = [a for a in active if a.end_ms > segment.start_ms]
        for other in active:
            if segment.speaker and other.speaker and other.speaker != segment.speaker:
                found.update((segment.id, other.id))
        active.append(segment)
    return found


# -- summaries -------------------------------------------------------------------


def _languages(segments: Sequence[v1.Segment]) -> list[v1.LanguageShare]:
    speech: Counter[str] = Counter()
    for s in segments:
        if s.language:
            speech[s.language] += s.end_ms - s.start_ms
    total = sum(speech.values())
    return [
        v1.LanguageShare(code=code, speech_ms=ms, share=round(ms / total, 4) if total else 0.0)
        for code, ms in sorted(speech.items(), key=lambda item: (-item[1], item[0]))
    ]


def _speakers(segments: Sequence[v1.Segment]) -> list[v1.Speaker]:
    ids = list(dict.fromkeys(s.speaker for s in segments if s.speaker))
    speakers = []
    for number, sid in enumerate(ids, start=1):
        own = [s for s in segments if s.speaker == sid]
        speakers.append(
            v1.Speaker(
                id=sid,
                label=f"Speaker {number}",
                speech_ms=sum(s.end_ms - s.start_ms for s in own),
                segment_count=len(own),
                sample_ranges=_samples(own, segments),
            )
        )
    return speakers


def _samples(own: Sequence[v1.Segment], segments: Sequence[v1.Segment]) -> list[v1.Range]:
    """The speaker's longest segments where no one else talks, at most 10 s each."""
    alone = [s for s in own if "overlap" not in s.flags]
    longest = sorted(alone, key=lambda s: (-(s.end_ms - s.start_ms), s.start_ms))[:SAMPLE_RANGES]
    return [v1.Range(start_ms=s.start_ms, end_ms=min(s.end_ms, s.start_ms + SAMPLE_MAX_MS)) for s in longest]


def _stats(segments: Sequence[v1.Segment]) -> v1.Stats:
    return v1.Stats(
        segment_count=len(segments),
        word_count=sum(len(s.text.split()) for s in segments),
        speech_ms=sum(s.end_ms - s.start_ms for s in segments),
    )


# -- stages and warnings -----------------------------------------------------------


def _stage(record: StageRecord, run: Run, segments: Sequence[v1.Segment], output: Output) -> v1.Stage:
    status, reason = _status(record, output.warnings)
    fields: dict[str, Any] = {"stage": record.stage, "status": status}
    if reason is not None:
        fields["reason"] = reason
    ran = record.status in ("ok", "failed") and record.reason != rec.IN_RECOGNITION
    if ran:
        fields.update(_ran(record, run))
    if status == "ok" and ran:
        fields.update(_coverage(record.stage, segments, output.warnings))
    fields.update(output.stage_fields.get(record.stage, {}))
    return v1.Stage(**fields)


def _status(record: StageRecord, warnings: Sequence[Mapping[str, Any]]) -> tuple[v1.StageStatus, str | None]:
    if record.status == "ok":
        return ("skipped", "native") if record.reason == rec.IN_RECOGNITION else ("ok", None)
    if record.status == "skipped":
        return "skipped", _REASONS.get(record.reason or "", record.reason)
    if record.status == "failed":
        codes = [str(w.get("code")) for w in warnings if w.get("stage") == record.stage and w.get("code")]
        # The stage's own failure code (``alignment_failed``) before any other warning of it.
        code = next((c for c in codes if c.endswith("_failed")), codes[0] if codes else "failed")
        return "failed", code
    return "failed", "not_finished"


def _ran(record: StageRecord, run: Run) -> dict[str, Any]:
    """Model, library, place and time of a stage that ran."""
    fields: dict[str, Any] = {"location": record.location or "local"}
    if record.model:
        fields["model"] = record.model
    if record.library:
        fields["library"] = record.library
    if record.location == "remote":  # audio left the deployment: to whom, never a device here
        fields.update({k: v for k, v in (("vendor", record.vendor), ("region", record.region)) if v})
    elif device := run.devices.get(record.stage):
        fields["device"] = device
    if record.duration_ms is not None:
        fields["duration_ms"] = record.duration_ms
    if record.stage == "alignment":
        fields["word_unit"] = "word"
    return fields


def _coverage(stage: str, segments: Sequence[v1.Segment], warnings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``partial`` when alignment or diarization left some segments out. Alignment that
    had no model for some languages: ``partial`` with ``no_model`` and the languages
    (``skipped`` when it timed no segment at all)."""
    if stage == "alignment":
        return _alignment_coverage(segments, warnings)
    if stage == "diarization" and any(s.speaker is None for s in segments):
        return {"status": "partial", "reason": "no_turn"}
    return {}


def _alignment_coverage(segments: Sequence[v1.Segment], warnings: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    skipped = sorted({str(w["language"]) for w in warnings if w.get("code") in _NO_ALIGNER and w.get("language")})
    if skipped:
        status = "partial" if any(s.word_timings == "aligned" for s in segments) else "skipped"
        return {"status": status, "reason": "no_model", "skipped_languages": skipped}
    if any(s.words is None for s in segments):
        return {"status": "partial", "reason": "failed"}
    return {}


def _warnings(given: Sequence[Mapping[str, Any]], segments: Sequence[v1.Segment]) -> list[v1.TranscriptWarning]:
    """The run's warnings; an alignment warning counts the segments without word timings."""
    without_words = sum(1 for s in segments if s.word_timings in ("unavailable", "failed"))
    out = []
    for w in given:
        extra = {"segments": without_words} if w.get("stage") == "alignment" and "segments" not in w else {}
        out.append(v1.TranscriptWarning.model_validate({**w, **extra}))
    return out

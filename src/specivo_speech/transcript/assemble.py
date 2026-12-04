"""Build a version 1 transcript document from an engine's raw output.

Only what is known goes in: a segment's ``confidence`` stays null (the engines report
log probabilities, not a confidence), ``words`` stay null when the engine gave none,
speakers come from the diarization labels, stages from what ran. The worker writes the
document once; nothing converts it later.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from specivo_speech.transcript import v1

# How many of a speaker's longest segments are listed as samples to listen to.
SAMPLE_RANGES = 3

# Engines that time words natively; the others time them by forced alignment.
_NATIVE_WORD_TIMES = frozenset({"gigaam"})

_SPACES = re.compile(r"\s+")

WordTimings = Literal["native", "aligned", "unavailable", "failed", "not_requested"]


@dataclass(frozen=True)
class Run:
    """What the worker knows about the run besides the engine's output."""

    transcript_id: uuid.UUID
    job_id: uuid.UUID
    file_id: uuid.UUID
    created_at: datetime
    request: dict[str, Any]  # the job's effective transcription settings
    model_id: str
    engine: str
    device: str | None
    duration_ms: int | None
    transcribe_ms: int
    word_timings: str  # required, preferred, off
    word_timings_supported: bool
    diarization: str  # required, preferred, off
    diarize_method: str  # pyannote or none (what ran)
    client_ref: str | None = None
    metadata: dict[str, Any] | None = None
    warnings: list[dict[str, Any]] = field(default_factory=list)


def ms(seconds: float | None) -> int:
    """Seconds (float) to whole milliseconds, never negative."""
    return max(0, round((seconds or 0.0) * 1000))


def assemble(raw: Mapping[str, Any], run: Run) -> dict[str, Any]:
    """The transcript document (JSON-ready) for ``raw``, the engine's
    ``{"result": {"segments": [...]}, "detected_language": ...}``."""
    language = _language(raw.get("detected_language"))
    engine_segments = [s for s in (raw.get("result") or {}).get("segments") or [] if isinstance(s, Mapping)]
    # Segment ids follow time: an engine that returns segments out of order (stable sort).
    engine_segments.sort(key=lambda s: _seconds(s.get("start")))
    # Speaker labels only from a diarization that ran (an engine may label on its own).
    speaker_ids = _speaker_ids(engine_segments) if run.diarize_method != "none" else {}
    context = _Context(run, language, speaker_ids)
    segments = [_segment(i, seg, context) for i, seg in enumerate(engine_segments)]
    document = v1.Transcript(
        id=run.transcript_id,
        job_id=run.job_id,
        created_at=run.created_at,
        complete=True,
        client_ref=run.client_ref,
        metadata=run.metadata,
        source=v1.Source(
            file_id=run.file_id,
            duration_ms=run.duration_ms,
            timeline=v1.Timeline(file_id=run.file_id),
        ),
        request=run.request,
        languages=_languages(language, segments),
        stages=_stages(run, segments),
        speakers=_speakers(segments, speaker_ids),
        segments=segments,
        warnings=[v1.TranscriptWarning(**w) for w in run.warnings],
        stats=_stats(segments),
    )
    return document.model_dump(mode="json")


def _seconds(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def _language(detected: object) -> str | None:
    return detected if isinstance(detected, str) and detected and detected != "auto" else None


def _speaker_ids(segments: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Engine labels (``SPEAKER_00``) to ``S1``, ``S2``, ... in order of first speech."""
    ids: dict[str, str] = {}
    for seg in segments:
        label = seg.get("speaker")
        if isinstance(label, str) and label and label not in ids:
            ids[label] = f"S{len(ids) + 1}"
    return ids


@dataclass(frozen=True)
class _Context:
    run: Run
    language: str | None
    speaker_ids: Mapping[str, str]


def _segment(index: int, seg: Mapping[str, Any], context: _Context) -> v1.Segment:
    start, end = ms(seg.get("start")), ms(seg.get("end"))
    text = _SPACES.sub(" ", str(seg.get("text") or "")).strip()
    text_raw = seg.get("text_raw")
    run = context.run
    words, timings = _words(seg.get("words"), run, run.word_timings != "off", bool(text))
    return v1.Segment(
        id=index,
        start_ms=start,
        end_ms=max(start, end),
        speaker=context.speaker_ids.get(seg.get("speaker") or ""),
        language=context.language,
        text=text,
        text_raw=text_raw.strip() if isinstance(text_raw, str) else None,
        confidence=None,
        words=words,
        word_timings=timings,
    )


def _words(raw_words: object, run: Run, want: bool, has_text: bool) -> tuple[list[v1.Word] | None, WordTimings]:
    """A segment's words and its ``word_timings`` value."""
    if not want:
        return None, "not_requested"
    if not run.word_timings_supported:
        return None, "unavailable"
    timed = list(_timed_words(raw_words))
    if not timed:
        return None, ("failed" if has_text else _how(run))
    return timed, _how(run)


def _how(run: Run) -> WordTimings:
    return "native" if run.engine in _NATIVE_WORD_TIMES else "aligned"


def _timed_words(raw_words: object) -> Iterable[v1.Word]:
    """The engine's words that carry both times (an unaligned word is left out)."""
    if not isinstance(raw_words, list):
        return
    for w in raw_words:
        if not isinstance(w, Mapping) or w.get("start") is None or w.get("end") is None:
            continue
        text = str(w.get("w", w.get("word", ""))).strip()
        conf = w.get("conf", w.get("score"))
        start = ms(w["start"])
        yield v1.Word(
            w=text,
            start_ms=start,
            end_ms=max(start, ms(w["end"])),
            conf=round(min(max(float(conf), 0.0), 1.0), 4) if isinstance(conf, (int, float)) else None,
        )


def _languages(language: str | None, segments: list[v1.Segment]) -> list[v1.LanguageShare]:
    if language is None:
        return []
    speech = sum(s.end_ms - s.start_ms for s in segments)
    return [v1.LanguageShare(code=language, speech_ms=speech, share=1.0)]


def _stages(run: Run, segments: list[v1.Segment]) -> list[v1.Stage]:
    stages = [
        v1.Stage(
            stage="recognition",
            status="ok",
            model=run.model_id,
            library=run.engine,
            location="local",
            device=run.device,
            duration_ms=run.transcribe_ms,
        )
    ]
    if run.engine not in _NATIVE_WORD_TIMES:
        stages.append(_alignment_stage(run, segments))
    stages.append(_diarization_stage(run, segments))
    return stages


def _alignment_stage(run: Run, segments: list[v1.Segment]) -> v1.Stage:
    if run.word_timings == "off":
        return v1.Stage(stage="alignment", status="skipped", reason="not_requested")
    if not run.word_timings_supported:
        return v1.Stage(stage="alignment", status="skipped", reason="unavailable")
    spoken = [s for s in segments if s.text]
    timed = [s for s in spoken if s.words]
    if len(timed) == len(spoken):
        return v1.Stage(stage="alignment", status="ok", library=run.engine)
    status = "partial" if timed else "failed"
    return v1.Stage(stage="alignment", status=status, reason="some segments have no word times", library=run.engine)


def _diarization_stage(run: Run, segments: list[v1.Segment]) -> v1.Stage:
    if run.diarization == "off":
        return v1.Stage(stage="diarization", status="skipped", reason="not_requested")
    if run.diarize_method == "none":
        return v1.Stage(stage="diarization", status="skipped", reason="unavailable")
    if not segments:
        return v1.Stage(stage="diarization", status="skipped", reason="no_speech", library=run.diarize_method)
    labelled = sum(1 for s in segments if s.speaker)
    if labelled == len(segments):
        return v1.Stage(stage="diarization", status="ok", library=run.diarize_method)
    status = "partial" if labelled else "failed"
    return v1.Stage(
        stage="diarization", status=status, reason="some segments have no speaker", library=run.diarize_method
    )


def _speakers(segments: list[v1.Segment], speaker_ids: Mapping[str, str]) -> list[v1.Speaker]:
    speakers = []
    for number, sid in enumerate(speaker_ids.values(), start=1):
        own = [s for s in segments if s.speaker == sid]
        longest = sorted(own, key=lambda s: s.end_ms - s.start_ms, reverse=True)[:SAMPLE_RANGES]
        speakers.append(
            v1.Speaker(
                id=sid,
                label=f"Speaker {number}",
                speech_ms=sum(s.end_ms - s.start_ms for s in own),
                segment_count=len(own),
                sample_ranges=[v1.Range(start_ms=s.start_ms, end_ms=s.end_ms) for s in longest],
            )
        )
    return speakers


def _stats(segments: list[v1.Segment]) -> v1.Stats:
    return v1.Stats(
        segment_count=len(segments),
        word_count=sum(len(s.text.split()) for s in segments),
        speech_ms=sum(s.end_ms - s.start_ms for s in segments),
    )

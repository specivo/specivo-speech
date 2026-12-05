"""The types every stage shares: audio, time ranges, chunks, languages, words, segments, turns.

All times are integer milliseconds on the timeline of the prepared recognition audio
(``AudioRef``), never seconds and never chunk-relative: an adapter that works on a chunk
shifts its times by the chunk's start before it returns them. The types are frozen
dataclasses of plain values (no arrays, no library objects), so a stage's output can be
written as a checkpoint and read back unchanged, and nothing from an ML library leaks
out of its adapter.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal


class StageName(StrEnum):
    """The adapter stages, in the order a job runs them (``prepare`` and ``assemble``,
    the core steps before and after them, are not adapter stages)."""

    VAD = "vad"
    LANGUAGE_ID = "language_id"
    RECOGNITION = "recognition"
    ALIGNMENT = "alignment"
    DIARIZATION = "diarization"
    PUNCTUATION = "punctuation"


# How a request wants an optional stage: ``required`` fails the job when the stage cannot
# run or fails; ``preferred`` records it as skipped or failed with a warning and goes on.
Requirement = Literal["required", "preferred"]


@dataclass(frozen=True, slots=True)
class AudioRef:
    """The prepared recognition audio as a local file (FLAC, 16-bit PCM, 16 kHz, mono).

    ``duration_ms`` is always known: the probed duration, or the FLAC header's.
    ``source_sample_rate`` is the rate of the upload before it was prepared, when known.
    ``channel`` is the index of the source channel this audio was split from, None for
    a mix down of all channels.
    """

    path: Path
    duration_ms: int
    sample_rate: int = 16000
    source_sample_rate: int | None = None
    channel: int | None = None


@dataclass(frozen=True, slots=True)
class Region:
    """A stretch of speech found by voice activity detection."""

    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class Chunk:
    """The unit a recogniser receives: a stretch of the audio cut at a pause.

    ``language`` is the language the chunk is routed to (a code), or None when the
    recogniser must find it. ``forced_cut`` says the chunk ends inside speech because
    no pause came before the recogniser's length limit.
    """

    index: int
    start_ms: int
    end_ms: int
    language: str | None = None
    forced_cut: bool = False


@dataclass(frozen=True, slots=True)
class LanguageScore:
    language: str
    confidence: float  # 0 to 1


@dataclass(frozen=True, slots=True)
class LanguageSpan:
    """The language identified for one chunk.

    ``chunk_index`` names the chunk; ``language`` and ``confidence`` are the answer;
    ``scores`` lists every candidate the identifier scored, highest first (empty when it
    gives only its answer), so the core can smooth across chunks and report shares.
    """

    chunk_index: int
    start_ms: int
    end_ms: int
    language: str
    confidence: float | None = None
    scores: tuple[LanguageScore, ...] = ()


@dataclass(frozen=True, slots=True)
class Word:
    """A word with its times. ``conf`` is 0 to 1, None when the model gives none. ``w``
    is the unit the model or aligner yields (a syllable group or a character for some
    languages)."""

    w: str
    start_ms: int
    end_ms: int
    conf: float | None = None


@dataclass(frozen=True, slots=True)
class RecSegment:
    """A recognised stretch of text.

    ``chunk_index`` is the index of the chunk it came from (equal to its
    ``RecognizedChunk``'s). ``confidence`` is 0 to 1 or None: never a log probability.
    ``text`` is the display form (punctuated when the model or a punctuator did so);
    ``text_raw`` the recogniser's own plain form when it has one, never derived from
    ``text``. ``words`` is None until a stage times them (the recogniser natively, or the
    aligner); ``word_source`` says which (``native`` or ``aligned``), None while there
    are none. ``speaker`` is set only by a recogniser that separates speakers itself (a
    remote vendor, or a whole engine wrapped as one stage); a diarization stage's turns
    take precedence over it in ``assemble``.
    """

    chunk_index: int
    start_ms: int
    end_ms: int
    text: str
    text_raw: str | None = None
    language: str | None = None
    confidence: float | None = None
    words: tuple[Word, ...] | None = None
    word_source: Literal["native", "aligned"] | None = None
    speaker: str | None = None


@dataclass(frozen=True, slots=True)
class RecognizedChunk:
    """What a recogniser yields once per chunk it finished, in any order.

    ``language`` is the language the chunk was recognised in (the routed one, or what
    the recogniser detected; None when unknown). A chunk without speech yields an item
    with no segments, so progress and the per-chunk language are known for every chunk.
    """

    chunk_index: int
    language: str | None
    segments: tuple[RecSegment, ...] = ()


@dataclass(frozen=True, slots=True)
class Turn:
    """A stretch of one speaker, from diarization. ``speaker`` is ``S1``, ``S2``, ..."""

    start_ms: int
    end_ms: int
    speaker: str


@dataclass(frozen=True, slots=True)
class VadOptions:
    """``threshold``: the speech probability (0 to 1) a frame needs. Speech shorter than
    ``min_speech_ms`` is dropped; a pause shorter than ``min_silence_ms`` does not end a
    region; each region is widened by ``speech_pad_ms`` on both sides (within the audio)."""

    min_speech_ms: int = 250
    min_silence_ms: int = 500
    threshold: float = 0.5
    speech_pad_ms: int = 400


@dataclass(frozen=True, slots=True)
class DiarizeOptions:
    num_speakers: int | None = None
    min_speakers: int | None = None
    max_speakers: int | None = None


@dataclass(frozen=True, slots=True)
class LanguageIdOptions:
    """``candidates``: the only languages an answer (and every score) may name; empty:
    any the model knows. ``per_chunk``: identify every chunk (a recording that switches
    language); else up to three samples of the file's speech, and one language wins."""

    candidates: tuple[str, ...] = ()
    per_chunk: bool = False


@dataclass(frozen=True, slots=True)
class RecognizeOptions:
    """``word_timings``: time words natively when the recogniser can (else the aligner
    does). ``hints``: names and terms to recognise as written (only recognisers with the
    ``hints`` capability use them). ``batch_size``: None for the adapter's own size (the
    worker's setting); the runner sets a smaller one after a ``ResourceExhausted``, and
    a recogniser never decodes more at once than its own size (the model pool reserves
    decode memory for that). ``candidates``: the only languages a
    recogniser that detects the language itself may answer with (empty: any).
    ``speakers``: for a recogniser that separates speakers itself, the diarization the
    request asks for; None means no speaker separation."""

    word_timings: bool = True
    hints: tuple[str, ...] = ()
    batch_size: int | None = None
    speakers: DiarizeOptions | None = None
    candidates: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RecognizerCapabilities:
    """What a recogniser does besides recognising, so the planner decides without
    knowing engine names (from the model registry now, the catalogue later).

    ``max_chunk_ms`` None with ``whole_file_only``: it takes the file as one chunk.
    ``languages`` empty: multilingual."""

    native_word_timings: bool = False
    separates_speakers: bool = False
    punctuates: bool = True
    detects_language: bool = False
    whole_file_only: bool = False
    max_chunk_ms: int | None = None
    hints: bool = False
    languages: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AdapterInfo:
    """What the transcript's stage record says about the adapter that ran."""

    name: str  # the adapter: "whisperx", "gigaam", "pyannote", ...
    library: str  # the library it wraps
    version: str | None = None  # the library's version, when known
    location: Literal["local", "remote"] = "local"
    extra: tuple[tuple[str, str], ...] = ()

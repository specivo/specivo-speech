"""Language identification in the core: what is identified, and what the answers decide.

The ``language_id`` stage asks an identifier (``stages.protocols.LanguageIdentifier``)
for the language of some stretches of speech. What it is given and what follows depends
on ``code_switching``:

**Whole file** (``off``): up to three samples, the longest chunk in each third of the
voiced time (not of the file: leading music or silence must not decide). Each answer's
scores are summed per language; the highest sum wins and every chunk gets that language.
Each language's share is its sum over the total. A winner under ``uncertain_share`` adds
``language_uncertain``; two languages above ``mixed_share`` each add
``mixed_language_suspected`` (resubmit with ``code_switching: "segments"``).

**Per chunk** (``segments``): every chunk is identified, then smoothed:

1. A chunk shorter than ``min_run_ms``, or answered with a confidence under
   ``min_confidence``, takes the language of its longer neighbour that is neither
   (without one it keeps its own).
2. A single chunk in another language between two runs of one language keeps its own
   only when it is longer than ``island_ms`` and its confidence is above
   ``island_confidence``.
3. At most ``max_languages`` languages per file: the ones with the least speech beyond
   that take the language of their nearest kept neighbour, with ``languages_merged``.

The thresholds are the deployment's settings (``LANGUAGE_*``), starting values to be
tuned on real recordings.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from specivo_speech.pipeline.state import PipelineState
from specivo_speech.stages.types import Chunk, LanguageScore, LanguageSpan

# How many samples a whole-file detection takes.
SAMPLES = 3

LANGUAGE_UNCERTAIN = "language_uncertain"
MIXED_LANGUAGE_SUSPECTED = "mixed_language_suspected"
LANGUAGES_MERGED = "languages_merged"


@dataclass(frozen=True)
class DetectionPolicy:
    """The thresholds of the detection (see the module docstring). Its ``repr`` is part
    of the stage's checkpoint key: a change runs the decision again."""

    uncertain_share: float = 0.6
    mixed_share: float = 0.3
    min_run_ms: int = 3000
    min_confidence: float = 0.5
    island_ms: int = 5000
    island_confidence: float = 0.8
    max_languages: int = 3


@dataclass(frozen=True)
class Detection:
    """What the detection decided: each chunk's language, each language's share
    (largest first), and the warnings it gives."""

    per_chunk: bool
    chunk_languages: Mapping[int, str] = field(default_factory=dict)
    shares: tuple[tuple[str, float], ...] = ()
    warnings: tuple[dict[str, Any], ...] = ()

    @property
    def language(self) -> str | None:
        """The language with the largest share (None: nothing was identified)."""
        return self.shares[0][0] if self.shares else None


def samples(chunks: Sequence[Chunk]) -> tuple[Chunk, ...]:
    """The chunks a whole-file detection identifies: the longest chunk in each third of
    the voiced time, in time order (every chunk when there are at most three)."""
    if len(chunks) <= SAMPLES:
        return tuple(chunks)
    total = sum(c.end_ms - c.start_ms for c in chunks) or 1
    best: dict[int, Chunk] = {}
    voiced = 0
    for chunk in chunks:
        length = chunk.end_ms - chunk.start_ms
        third = min(SAMPLES - 1, (voiced + length // 2) * SAMPLES // total)
        voiced += length
        if third not in best or length > best[third].end_ms - best[third].start_ms:
            best[third] = chunk
    return tuple(sorted(best.values(), key=lambda c: c.start_ms))


def _scores(span: LanguageSpan) -> tuple[LanguageScore, ...]:
    if span.scores:
        return span.scores
    return (LanguageScore(span.language, 1.0 if span.confidence is None else span.confidence),)


def _shares(weights: Mapping[str, float]) -> tuple[tuple[str, float], ...]:
    total = sum(weights.values())
    ranked = sorted(weights.items(), key=lambda item: (-item[1], item[0]))
    return tuple((code, round(w / total, 4) if total > 0 else 0.0) for code, w in ranked)


def whole_file(chunks: Sequence[Chunk], spans: Iterable[LanguageSpan], policy: DetectionPolicy) -> Detection:
    """One language for every chunk: the highest summed score of the samples."""
    summed: dict[str, float] = {}
    for span in spans:
        for score in _scores(span):
            summed[score.language] = summed.get(score.language, 0.0) + max(score.confidence, 0.0)
    shares = _shares(summed)
    if not shares:
        return Detection(per_chunk=False)
    winner, share = shares[0]
    warnings: list[dict[str, Any]] = []
    if share < policy.uncertain_share:
        warnings.append(
            _warning(LANGUAGE_UNCERTAIN, f"The language was detected with a share of {share:.2f}.", language=winner)
        )
    mixed = [code for code, s in shares if s > policy.mixed_share]
    if len(mixed) >= 2:
        message = (
            f"The recording seems to mix {', '.join(mixed)}; resubmit with code_switching: segments "
            "to route each part to its own language."
        )
        warnings.append(_warning(MIXED_LANGUAGE_SUSPECTED, message, languages=mixed))
    return Detection(False, {c.index: winner for c in chunks}, shares, tuple(warnings))


def per_chunk(chunks: Sequence[Chunk], spans: Iterable[LanguageSpan], policy: DetectionPolicy) -> Detection:
    """A language for every chunk, smoothed (see the module docstring)."""
    found = {s.chunk_index: s for s in spans}
    ordered = [c for c in sorted(chunks, key=lambda c: c.start_ms) if c.index in found]
    if not ordered:
        return Detection(per_chunk=True)
    labels = [found[c.index].language for c in ordered]
    confidence = [_confidence(found[c.index]) for c in ordered]
    labels = _absorb_weak(ordered, labels, confidence, policy)
    labels = _drop_islands(ordered, labels, confidence, policy)
    labels, dropped = _cap_languages(ordered, labels, policy.max_languages)
    speech: Counter[str] = Counter()
    for chunk, language in zip(ordered, labels, strict=True):
        speech[language] += chunk.end_ms - chunk.start_ms
    warnings = []
    if dropped:
        message = f"At most {policy.max_languages} languages per file; {', '.join(dropped)} merged into neighbours."
        warnings.append(_warning(LANGUAGES_MERGED, message, languages=dropped))
    languages = {c.index: language for c, language in zip(ordered, labels, strict=True)}
    return Detection(True, languages, _shares(speech), tuple(warnings))


def _confidence(span: LanguageSpan) -> float:
    if span.confidence is not None:
        return span.confidence
    return next((s.confidence for s in span.scores if s.language == span.language), 1.0)


def _length(chunk: Chunk) -> int:
    return chunk.end_ms - chunk.start_ms


def _absorb_weak(
    chunks: Sequence[Chunk], labels: list[str], confidence: Sequence[float], policy: DetectionPolicy
) -> list[str]:
    """A short or unsure chunk takes the language of its longer strong neighbour (long
    and sure enough itself); without a strong neighbour it keeps its own."""
    strong = [_length(c) >= policy.min_run_ms and confidence[i] >= policy.min_confidence for i, c in enumerate(chunks)]
    out = list(labels)
    for i in range(len(chunks)):
        if strong[i]:
            continue
        neighbours = [j for j in (i - 1, i + 1) if 0 <= j < len(chunks) and strong[j]]
        if neighbours:
            longer = max(neighbours, key=lambda j: (_length(chunks[j]), -j))
            out[i] = labels[longer]
    return out


def _drop_islands(
    chunks: Sequence[Chunk], labels: list[str], confidence: Sequence[float], policy: DetectionPolicy
) -> list[str]:
    """A single chunk of language B between two runs of language A becomes A unless it
    is long and sure."""
    out = list(labels)
    for i in range(1, len(chunks) - 1):
        before, here, after = out[i - 1], out[i], labels[i + 1]
        if here == before or before != after:
            continue
        if _length(chunks[i]) > policy.island_ms and confidence[i] > policy.island_confidence:
            continue
        out[i] = before
    return out


def _cap_languages(chunks: Sequence[Chunk], labels: list[str], most: int) -> tuple[list[str], list[str]]:
    """Only the ``most`` languages with the most speech stay; the chunks of the others
    take the language of the nearest kept chunk (the earlier one on a tie)."""
    speech: Counter[str] = Counter()
    for chunk, language in zip(chunks, labels, strict=True):
        speech[language] += _length(chunk)
    ranked = sorted(speech, key=lambda code: (-speech[code], code))
    kept, dropped = set(ranked[: max(most, 1)]), sorted(ranked[max(most, 1) :])
    if not dropped:
        return labels, []
    kept_at = [i for i, language in enumerate(labels) if language in kept]
    out = [
        language if language in kept else labels[min(kept_at, key=lambda j: (abs(j - i), j))]
        for i, language in enumerate(labels)
    ]
    return out, dropped


def _warning(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"code": code, "stage": "language_id", "message": message, **extra}


@dataclass(frozen=True)
class LanguageAssigner:
    """Runs after the ``language_id`` stage (``PlannedStage.then``): the detection's
    decision, and each chunk routed to its language. Its ``repr`` is part of the stage's
    checkpoint key."""

    policy: DetectionPolicy
    per_chunk: bool = False

    def __call__(self, state: PipelineState) -> PipelineState:
        decide = per_chunk if self.per_chunk else whole_file
        detection = decide(state.chunks, state.languages or (), self.policy)
        chunks = tuple(replace(c, language=detection.chunk_languages.get(c.index, c.language)) for c in state.chunks)
        return replace(state, chunks=chunks, detection=detection)

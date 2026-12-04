"""The planner: which model runs each stage of a transcription, decided at submit.

``plan(request, available, rules)`` takes the request (language, tier, pins per stage,
word timings and diarization modes), the models available now (the catalogue entries
that live workers registered as loadable) and the deployment's routing rules, and gives
a ``Plan``, stored on the job and run by the worker as it is. What cannot run is refused
here (``PlanRefused``, a 422 at submit), never after the job waited in the queue.

Rules, in order (the models and routing design page, section 4):

1. Policy: only local models exist yet, so nothing is removed.
2. Pins: a pinned model that is unknown or not available is ``model_unavailable``; one
   that does not cover the language is ``unsupported_language``. Never a substitute.
3. Language: recognisers that list the language; for ``auto``, recognisers that detect
   the language. None: ``unsupported_language``.
4. Deployment rules, first match wins: ``{language: th, tier: accurate, use: ...}``. A
   rule whose model is not available or does not cover the language is passed over.
5. Built-in order for what is left: the requested tier (default ``balanced``; else the
   nearest, noted as ``tier:nearest``), a model of one language before a multilingual
   one, local before remote, then the least memory, then the id.
6. Aligner per language from the available ones, only when the recogniser gives no
   word timings itself and word timings are not ``off``.
7. Diarizer: the pinned one, else the first available. ``required`` with none:
   ``diarization_unavailable``; ``preferred``: the stage is ``unavailable``.

Every choice keeps its reason (``pin``, ``deployment[0]``, ``tier``, ...).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from specivo_speech.core.settings import ConfigurationError, RoutingRule
from specivo_speech.registry.catalogue import TIERS, ModelEntry, primary

PLAN_VERSION = 1
AUTO = "auto"

# Stage statuses in a plan.
PLANNED = "planned"
IN_RECOGNITION = "in_recognition"
UNAVAILABLE = "unavailable"
NOT_REQUESTED = "not_requested"

# Refusal codes (the API's 422 codes).
MODEL_UNAVAILABLE = "model_unavailable"
UNSUPPORTED_LANGUAGE = "unsupported_language"
ALIGNMENT_UNAVAILABLE = "alignment_unavailable"
DIARIZATION_UNAVAILABLE = "diarization_unavailable"


class PlanRefused(Exception):
    """The request cannot run here: ``code`` and ``details`` for the 422 answer."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.details = code, message, details or {}


class InvalidPlan(ValueError):
    """A job's stored plan cannot be read (a job made before plans existed, or a bug).
    Not retried."""


@dataclass(frozen=True)
class Request:
    language: str  # a code, or "auto"
    tier: str = "balanced"
    pins: Mapping[str, str] = field(default_factory=dict)  # stage -> model id
    word_timings: str = "preferred"  # required, preferred, off
    diarization: str = "preferred"  # required, preferred, off


@dataclass(frozen=True)
class Choice:
    """One stage's decision. ``models``: the alignment's model per language."""

    status: str
    model: str | None = None
    rule: str | None = None
    mode: str | None = None
    models: Mapping[str, str] | None = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"status": self.status}
        for name in ("model", "rule", "mode"):
            if getattr(self, name) is not None:
                out[name] = getattr(self, name)
        if self.models is not None:
            out["models"] = dict(self.models)
        return out

    @classmethod
    def of(cls, data: Mapping[str, Any]) -> Choice:
        models = data.get("models")
        return cls(
            status=str(data["status"]),
            model=data.get("model"),
            rule=data.get("rule"),
            mode=data.get("mode"),
            models=dict(models) if isinstance(models, Mapping) else None,
        )


@dataclass(frozen=True)
class Plan:
    language: str
    tier: str
    vad: Choice
    recognition: Choice
    alignment: Choice
    diarization: Choice
    punctuation: Choice

    @property
    def recognizer(self) -> str:
        return self.recognition.model or ""

    def stages(self) -> dict[str, Choice]:
        return {
            "vad": self.vad,
            "recognition": self.recognition,
            "alignment": self.alignment,
            "diarization": self.diarization,
            "punctuation": self.punctuation,
        }

    def models(self) -> list[str]:
        """Every model id the plan names (what a worker must have)."""
        ids = [c.model for c in self.stages().values() if c.model]
        ids += [m for c in self.stages().values() if c.models for m in c.models.values()]
        return list(dict.fromkeys(ids))

    def to_json(self) -> dict[str, Any]:
        return {
            "version": PLAN_VERSION,
            "language": self.language,
            "tier": self.tier,
            "stages": {name: choice.to_json() for name, choice in self.stages().items()},
        }

    @classmethod
    def from_json(cls, data: Any) -> Plan:
        if not isinstance(data, Mapping) or data.get("version") != PLAN_VERSION:
            raise InvalidPlan("the job has no plan of a known version")
        try:
            stages = {name: Choice.of(data["stages"][name]) for name in _STAGES}
            return cls(language=str(data["language"]), tier=str(data["tier"]), **stages)
        except (KeyError, TypeError, AttributeError) as exc:
            raise InvalidPlan(f"the job's plan is incomplete: {exc}") from exc


_STAGES = ("vad", "recognition", "alignment", "diarization", "punctuation")


# -- the request against what is available ----------------------------------------


@dataclass(frozen=True)
class Available:
    """The models that can run now, by id."""

    entries: Mapping[str, ModelEntry]

    @classmethod
    def of(cls, entries: Iterable[ModelEntry]) -> Available:
        return cls({e.id: e for e in entries})

    def of_kind(self, kind: str) -> list[ModelEntry]:
        return [e for e in self.entries.values() if e.kind == kind]

    def languages(self) -> list[str]:
        return sorted({lang for e in self.of_kind("recognizer") for lang in e.languages})


def _unavailable(stage: str, model_id: str, known: bool, available: Available, kind: str) -> PlanRefused:
    where = "is not installed on any running worker" if known else "is not in the catalogue"
    return PlanRefused(
        MODEL_UNAVAILABLE,
        f"The pinned {stage} model {where}; see GET /v1/capabilities.",
        {"stage": stage, "model": model_id, "available": [e.id for e in available.of_kind(kind)]},
    )


def _pinned(
    stage: str, kind: str, request: Request, available: Available, known: Callable[[str], bool]
) -> ModelEntry | None:
    model_id = request.pins.get(stage)
    if model_id is None:
        return None
    entry = available.entries.get(model_id)
    if entry is None or entry.kind != kind:
        raise _unavailable(stage, model_id, known(model_id), available, kind)
    return entry


def _serves(entry: ModelEntry, language: str) -> bool:
    """A recogniser can take this request's language."""
    return entry.detects_language if language == AUTO else entry.covers(language)


def _unsupported(language: str, available: Available, model: str | None = None) -> PlanRefused:
    if model is not None:
        message = f"The pinned model {model} does not cover this language."
    elif language == AUTO:
        message = "No installed model detects the language; give `language`."
    else:
        message = "No installed model covers this language."
    details: dict[str, Any] = {"language": language, "supported": available.languages()}
    if model is not None:
        details["model"] = model
    return PlanRefused(UNSUPPORTED_LANGUAGE, message, details)


def _rule_matches(rule: RoutingRule, request: Request) -> bool:
    if rule.tier is not None and rule.tier != request.tier:
        return False
    if rule.language is None:
        return True
    return request.language != AUTO and any(
        request.language == lang or request.language.split("-")[0] == lang for lang in rule.language
    )


def _by_rule(request: Request, available: Available, rules: Sequence[RoutingRule]) -> Choice | None:
    for i, rule in enumerate(rules):
        if not _rule_matches(rule, request):
            continue
        entry = available.entries.get(rule.use)
        if entry is not None and entry.kind == "recognizer" and _serves(entry, request.language):
            return Choice(PLANNED, model=entry.id, rule=f"deployment[{i}]")
    return None


def _tier_distance(entry: ModelEntry, tier: str) -> tuple[int, int]:
    wanted = TIERS.index(tier) if tier in TIERS else TIERS.index("balanced")
    have = TIERS.index(entry.tier)
    return abs(have - wanted), -have  # the nearer tier; on a tie the more accurate one


def _built_in_key(tier: str) -> Callable[[ModelEntry], tuple]:
    def key(entry: ModelEntry) -> tuple:
        return (
            _tier_distance(entry, tier),
            0 if len(entry.languages) == 1 else 1,
            0 if entry.location == "local" else 1,
            entry.cost(),
            entry.id,
        )

    return key


def _recognition(
    request: Request, available: Available, rules: Sequence[RoutingRule], known: Callable[[str], bool]
) -> tuple[Choice, str]:
    """The recogniser and the language the job runs in."""
    pinned = _pinned("recognition", "recognizer", request, available, known)
    if pinned is not None:
        return _pinned_recognizer(pinned, request, available)
    candidates = [e for e in available.of_kind("recognizer") if _serves(e, request.language)]
    if not candidates:
        raise _unsupported(request.language, available)
    chosen = _by_rule(request, available, rules)
    if chosen is not None:
        return chosen, _listed(available.entries[chosen.model or ""], request.language)
    best = min(candidates, key=_built_in_key(request.tier))
    rule = "tier" if best.tier == request.tier else "tier:nearest"
    return Choice(PLANNED, model=best.id, rule=rule), _listed(best, request.language)


def _listed(entry: ModelEntry, language: str) -> str:
    """The code the model lists for ``language`` (``pt-BR`` runs as ``pt`` on a model
    that lists ``pt``): the recogniser and the aligner get a code they know."""
    if language == AUTO or language in entry.languages:
        return language
    return primary(language)


def _pinned_recognizer(entry: ModelEntry, request: Request, available: Available) -> tuple[Choice, str]:
    language = request.language
    if language == AUTO and not entry.detects_language and len(entry.languages) == 1:
        language = entry.languages[0]  # a model of one language, pinned: its language
    elif not _serves(entry, language):
        raise _unsupported(language, available, entry.id)
    return Choice(PLANNED, model=entry.id, rule="pin"), _listed(entry, language)


def _aligners(available: Available, languages: Iterable[str]) -> dict[str, str]:
    """The aligner of each language: of one language before many, then the least memory."""
    out: dict[str, str] = {}
    ranked = sorted(available.of_kind("aligner"), key=lambda e: (len(e.languages) != 1, e.cost(), e.id))
    for language in languages:
        entry = next((e for e in ranked if e.covers(language)), None)
        if entry is not None:
            out[language] = entry.id
    return out


def _alignment(
    request: Request, recognizer: ModelEntry, language: str, available: Available, known: Callable[[str], bool]
) -> Choice:
    mode = request.word_timings
    if mode == "off":
        return Choice(NOT_REQUESTED, mode=mode)
    if recognizer.native_word_timings:
        return Choice(IN_RECOGNITION, mode=mode)
    pinned = _pinned("alignment", "aligner", request, available, known)
    if pinned is not None:
        return _pinned_aligner(pinned, mode, recognizer, language, available)
    # auto: the language is known only after recognition, so every language the
    # recogniser may find needs its aligner when word timings are required.
    wanted = list(recognizer.languages) if language == AUTO else [language]
    models = _aligners(available, wanted)
    missing = [lang for lang in wanted if lang not in models]
    if models and not (mode == "required" and missing):
        return Choice(PLANNED, mode=mode, rule="coverage", models=models)
    if mode == "required":
        raise _no_aligner(language, recognizer, missing)
    return Choice(UNAVAILABLE, mode=mode)


def _no_aligner(language: str, recognizer: ModelEntry, missing: list[str]) -> PlanRefused:
    if language == AUTO:
        message = (
            "Word timings are required, and not every language the recogniser may detect has an installed "
            "aligner; give `language`."
        )
    else:
        message = "No installed aligner covers this language, and the recogniser gives no word timings."
    return PlanRefused(
        ALIGNMENT_UNAVAILABLE, message, {"language": language, "recognizer": recognizer.id, "uncovered": missing}
    )


def _pinned_aligner(
    pinned: ModelEntry, mode: str, recognizer: ModelEntry, language: str, available: Available
) -> Choice:
    if language != AUTO:
        if not pinned.covers(language):
            raise _unsupported(language, available, pinned.id)
        return Choice(PLANNED, mode=mode, rule="pin", models={language: pinned.id})
    # auto: the pin serves the detected language when it is one of the aligner's.
    missing = [lang for lang in recognizer.languages if not pinned.covers(lang)]
    if mode == "required" and missing:
        raise _no_aligner(language, recognizer, missing)
    return Choice(PLANNED, mode=mode, rule="pin", models=dict.fromkeys(pinned.languages, pinned.id))


def _diarization(request: Request, available: Available, known: Callable[[str], bool]) -> Choice:
    mode = request.diarization
    if mode == "off":
        return Choice(NOT_REQUESTED, mode=mode)
    pinned = _pinned("diarization", "diarizer", request, available, known)
    if pinned is not None:
        return Choice(PLANNED, model=pinned.id, mode=mode, rule="pin")
    found = sorted(available.of_kind("diarizer"), key=lambda e: (e.cost(), e.id))
    if found:
        return Choice(PLANNED, model=found[0].id, mode=mode, rule="default")
    if mode == "required":
        raise PlanRefused(DIARIZATION_UNAVAILABLE, "No speaker separation model is installed on any running worker.")
    return Choice(UNAVAILABLE, mode=mode)


def _vad(available: Available) -> Choice:
    found = sorted(available.of_kind("vad"), key=lambda e: (e.cost(), e.id))
    if not found:
        raise PlanRefused(
            MODEL_UNAVAILABLE, "No voice activity model is available on any running worker.", {"stage": "vad"}
        )
    return Choice(PLANNED, model=found[0].id, rule="default")


def check_rules(rules: Sequence[RoutingRule], known: Mapping[str, ModelEntry]) -> None:
    """Every rule names a recogniser of the catalogue (``ConfigurationError``
    otherwise): a typo would be passed over silently on every request."""
    for i, rule in enumerate(rules):
        entry = known.get(rule.use)
        if entry is None or entry.kind != "recognizer":
            what = "is not in the model catalogue" if entry is None else f"is a {entry.kind}, not a recognizer"
            raise ConfigurationError(f"ROUTING_RULES[{i}]: model '{rule.use}' {what}")


def plan(
    request: Request,
    available: Available,
    rules: Sequence[RoutingRule] = (),
    known: Callable[[str], bool] = lambda _id: False,
) -> Plan:
    """The plan of ``request``, or ``PlanRefused``. ``known``: the id is in the catalogue
    (only the refusal's message depends on it)."""
    recognition, language = _recognition(request, available, rules, known)
    recognizer = available.entries[recognition.model or ""]
    punctuation = Choice(IN_RECOGNITION) if recognizer.capability("punctuation", False) else Choice(UNAVAILABLE)
    return Plan(
        language=language,
        tier=request.tier,
        vad=_vad(available),
        recognition=recognition,
        alignment=_alignment(request, recognizer, language, available, known),
        diarization=_diarization(request, available, known),
        punctuation=punctuation,
    )

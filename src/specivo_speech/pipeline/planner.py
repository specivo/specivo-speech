"""The planner: which model runs each stage of a transcription, decided at submit.

``plan(request, available, rules)`` takes the request (language, tier, pins per stage,
word timings and diarization modes), the models available now (the catalogue entries
that live workers registered as loadable) and the deployment's routing rules, and gives
a ``Plan``, stored on the job and run by the worker as it is. ``available`` is one pool's:
``pipeline.pool_choice`` plans a request for each inference pool and takes the best match. What cannot run is refused
here (``PlanRefused``, a 422 at submit), never after the job waited in the queue.

Rules, in order (the models and routing design page, section 4):

1. Policy: the caller removes the remote models the request's policy does not allow
   from ``available`` first (``api.v1.services.transcriptions``; ``core.remote_policy``).
2. Pins: a pinned model that is unknown or not available is ``model_unavailable``; one
   that does not cover the language is ``unsupported_language``. Never a substitute.
3. Language: recognisers that list the language. For ``auto`` (or a candidate list,
   ``language_candidates``) the language is detected first (the ``language_id`` stage): the
   detector is a recogniser that detects the language (and covers every candidate),
   chosen by the rules below, and every language it may answer with is routed on its own
   by the same rules (``recognition.models``: the languages whose recogniser is another
   one). None that detects: ``language_detection_unavailable``, unless only one language
   is installed (then that one runs). One candidate: that language, no detection.
4. Deployment rules, first match wins: ``{language: th, tier: accurate, use: ...}``. A
   rule whose model is not available or does not cover the language is passed over.
5. Built-in order for what is left: the requested tier (default ``balanced``; else the
   nearest, noted as ``tier:nearest``), a model of one language before a multilingual
   one, local before remote, then the least memory, then the id.
6. Aligner per language from the available ones (every language the job may run in),
   only for the languages whose recogniser gives no word timings itself, and only when
   word timings are not ``off``.
7. Diarizer: the pinned one, else the first available. ``required`` with none:
   ``diarization_unavailable``; ``preferred``: the stage is ``unavailable``.

Every choice keeps its reason (``pin``, ``deployment[0]``, ``tier``, ...).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from specivo_speech.core.routing_rules import RoutingRule
from specivo_speech.core.settings import ConfigurationError
from specivo_speech.registry.catalogue import TIERS, ModelEntry, primary

PLAN_VERSION = 1
AUTO = "auto"

# Stage statuses in a plan.
PLANNED = "planned"
IN_RECOGNITION = "in_recognition"
NOT_NEEDED = "not_needed"
UNAVAILABLE = "unavailable"
NOT_REQUESTED = "not_requested"

# Refusal codes (the API's 422 codes).
MODEL_UNAVAILABLE = "model_unavailable"
UNSUPPORTED_LANGUAGE = "unsupported_language"
ALIGNMENT_UNAVAILABLE = "alignment_unavailable"
DIARIZATION_UNAVAILABLE = "diarization_unavailable"
LANGUAGE_DETECTION_UNAVAILABLE = "language_detection_unavailable"

# ``code_switching``: one language for the whole file, or one per chunk.
CODE_SWITCHING = ("off", "segments")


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
    candidates: tuple[str, ...] = ()  # the only languages detection may answer with
    code_switching: str = "off"  # off: one language per file; segments: one per chunk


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
    """The model of each stage. ``language`` is ``auto`` when it is detected: then
    ``language_id`` names the detector, ``recognition.model`` is the recogniser of every
    language that ``recognition.models`` does not route to another one, ``candidates``
    the only languages detection may answer with (empty: any of the detector's) and
    ``code_switching`` whether each chunk is detected on its own (``segments``)."""

    language: str
    tier: str
    vad: Choice
    recognition: Choice
    alignment: Choice
    diarization: Choice
    punctuation: Choice
    language_id: Choice = field(default_factory=lambda: Choice(NOT_NEEDED))
    candidates: tuple[str, ...] = ()
    code_switching: str = "off"
    # The inference pool whose workers run the job (``pipeline.pool_choice``, added in 0.4.0);
    # None: not chosen, the job goes to ``inference`` (``core.pools.planned``).
    pool: str | None = None

    @property
    def recognizer(self) -> str:
        """The recogniser of the job (with per-language routing: of every language not
        routed to another one, and the language detector)."""
        return self.recognition.model or ""

    def recognizer_for(self, language: str | None) -> str:
        """The recogniser routed for ``language`` (None: not known)."""
        routed = self.recognition.models or {}
        if language is None:
            return self.recognizer
        return routed.get(language) or routed.get(primary(language)) or self.recognizer

    def recognizers(self) -> list[str]:
        """Every recogniser the plan may run, the main one first."""
        return list(dict.fromkeys([self.recognizer, *(self.recognition.models or {}).values()]))

    def stages(self) -> dict[str, Choice]:
        return {
            "vad": self.vad,
            "language_id": self.language_id,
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
        out: dict[str, Any] = {
            "version": PLAN_VERSION,
            "language": self.language,
            "tier": self.tier,
            "stages": {name: choice.to_json() for name, choice in self.stages().items()},
        }
        if self.candidates:
            out["candidates"] = list(self.candidates)
        if self.code_switching != "off":
            out["code_switching"] = self.code_switching
        if self.pool is not None:
            out["pool"] = self.pool
        return out

    @classmethod
    def from_json(cls, data: Any) -> Plan:
        """A stored plan. One made before the language identification stage existed has
        no ``language_id``: its detection runs inside the recogniser, as it did then."""
        if not isinstance(data, Mapping) or data.get("version") != PLAN_VERSION:
            raise InvalidPlan("the job has no plan of a known version")
        try:
            stages = {name: Choice.of(data["stages"][name]) for name in _STAGES}
            language = str(data["language"])
            found = data["stages"].get("language_id")
            if isinstance(found, Mapping):
                language_id = Choice.of(found)
            else:
                language_id = Choice(IN_RECOGNITION if language == AUTO else NOT_NEEDED)
            return cls(
                language=language,
                tier=str(data["tier"]),
                language_id=language_id,
                candidates=tuple(str(c) for c in data.get("candidates") or ()),
                code_switching=str(data.get("code_switching") or "off"),
                pool=str(data["pool"]) if data.get("pool") else None,
                **stages,
            )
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


def _serves(entry: ModelEntry, language: str, candidates: Sequence[str] = ()) -> bool:
    """A recogniser can take this request's language: for ``auto``, it detects the
    language and covers every candidate. A remote model never detects (no audio leaves
    only to find its language); a detected language may still be routed to one."""
    if language == AUTO:
        return entry.location == "local" and entry.detects_language and all(entry.covers(c) for c in candidates)
    return entry.covers(language)


def _unsupported(language: str, available: Available, model: str | None = None) -> PlanRefused:
    message = (
        f"The pinned model {model} does not cover this language."
        if model
        else "No installed model covers this language."
    )
    details: dict[str, Any] = {"language": language, "supported": available.languages()}
    if model is not None:
        details["model"] = model
    return PlanRefused(UNSUPPORTED_LANGUAGE, message, details)


def no_detection(request: Request, available: Available) -> PlanRefused:
    """Detection is needed and nothing installed detects. A plain ``auto`` keeps the
    answer it had before detection options existed (``unsupported_language``, with
    ``reason``); ``language_candidates`` or ``code_switching`` get ``language_detection_unavailable``."""
    if not request.candidates and request.code_switching == "off":
        details = {"language": AUTO, "supported": available.languages(), "reason": "detection_unavailable"}
        return PlanRefused(UNSUPPORTED_LANGUAGE, "No installed model detects the language; give `language`.", details)
    details: dict[str, Any] = {"supported": available.languages()}
    if request.candidates:
        details["candidates"] = list(request.candidates)
        message = "No installed model detects the language among these candidates; give `language`."
    else:
        message = "No installed model detects the language; give `language`."
    return PlanRefused(LANGUAGE_DETECTION_UNAVAILABLE, message, details)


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
        if entry is not None and entry.kind == "recognizer" and _serves(entry, request.language, request.candidates):
            return Choice(PLANNED, model=entry.id, rule=f"deployment[{i}]")
    return None


def tier_distance(entry: ModelEntry, tier: str) -> tuple[int, int]:
    wanted = TIERS.index(tier) if tier in TIERS else TIERS.index("balanced")
    have = TIERS.index(entry.tier)
    return abs(have - wanted), -have  # the nearer tier; on a tie the more accurate one


def _built_in_key(tier: str) -> Callable[[ModelEntry], tuple]:
    def key(entry: ModelEntry) -> tuple:
        return (
            tier_distance(entry, tier),
            0 if len(entry.languages) == 1 else 1,
            0 if entry.location == "local" else 1,
            entry.cost(),
            entry.id,
        )

    return key


def _routed(request: Request, available: Available, rules: Sequence[RoutingRule]) -> Choice:
    """The recogniser of the request's language (no pin): a deployment rule, else the
    built-in order. For ``auto``: the detector."""
    candidates = [e for e in available.of_kind("recognizer") if _serves(e, request.language, request.candidates)]
    if not candidates:
        raise (
            no_detection(request, available) if request.language == AUTO else _unsupported(request.language, available)
        )
    chosen = _by_rule(request, available, rules)
    if chosen is not None:
        return chosen
    best = min(candidates, key=_built_in_key(request.tier))
    return Choice(PLANNED, model=best.id, rule="tier" if best.tier == request.tier else "tier:nearest")


def _listed(entry: ModelEntry, language: str) -> str:
    """The code the model lists for ``language`` (``pt-BR`` runs as ``pt`` on a model
    that lists ``pt``): the recogniser and the aligner get a code they know."""
    if language == AUTO or language in entry.languages:
        return language
    return primary(language)


def _pinned_recognizer(entry: ModelEntry, request: Request, available: Available) -> tuple[Choice, str]:
    language = request.language
    uncovered = [c for c in request.candidates if not entry.covers(c)]
    if uncovered:
        raise _unsupported(uncovered[0], available, entry.id)
    detects = entry.detects_language and entry.location == "local"
    if language == AUTO and not detects and len(entry.languages) == 1:
        language = entry.languages[0]  # a model of one language, pinned: its language
    elif language == AUTO and not detects:
        raise no_detection(request, available)
    elif not _serves(entry, language, request.candidates):
        raise _unsupported(language, available, entry.id)
    return Choice(PLANNED, model=entry.id, rule="pin"), _listed(entry, language)


@dataclass(frozen=True)
class _Routing:
    """The recognition side of a plan: the recogniser (with per-language routes), the
    language the job runs in (``auto``: detected), the detector, and every language the
    job may run in."""

    recognition: Choice
    language: str
    language_id: Choice
    languages: tuple[str, ...]

    def model_for(self, language: str) -> str:
        return (self.recognition.models or {}).get(language) or self.recognition.model or ""

    def models(self) -> list[str]:
        return list(dict.fromkeys([self.recognition.model or "", *(self.recognition.models or {}).values()]))


def _fixed(choice: Choice, language: str) -> _Routing:
    return _Routing(choice, language, Choice(NOT_NEEDED), (language,))


def _recognition(
    request: Request, available: Available, rules: Sequence[RoutingRule], known: Callable[[str], bool]
) -> _Routing:
    """The recogniser of each language the job may run in, and the detector."""
    pinned = _pinned("recognition", "recognizer", request, available, known)
    if pinned is not None:
        choice, language = _pinned_recognizer(pinned, request, available)
        if language != AUTO:
            return _fixed(choice, language)
        detector = Choice(PLANNED, model=pinned.id, rule="pin")
        return _Routing(choice, AUTO, detector, request.candidates or pinned.languages)
    chosen = _routed(request, available, rules)
    entry = available.entries[chosen.model or ""]
    if request.language != AUTO:
        return _fixed(chosen, _listed(entry, request.language))
    # Detected: each language the detector may answer with gets its own route.
    languages = request.candidates or entry.languages
    others: dict[str, str] = {}
    for language in languages:
        own = _routed(replace(request, language=language, candidates=()), available, rules).model or ""
        if own != entry.id:
            others[language] = own
    recognition = Choice(chosen.status, model=chosen.model, rule=chosen.rule, models=others or None)
    return _Routing(recognition, AUTO, Choice(PLANNED, model=entry.id, rule="recognizer"), languages)


def _resolved(request: Request, available: Available) -> Request:
    """The request with its languages settled: candidates as primary subtags, each one
    covered by some recogniser; one candidate is that language; ``auto`` on a deployment
    that cannot detect runs its one language."""
    candidates = tuple(dict.fromkeys(primary(c) for c in request.candidates))
    for candidate in candidates:
        if not any(e.covers(candidate) for e in available.of_kind("recognizer")):
            raise _unsupported(candidate, available)
    if len(candidates) == 1:
        return replace(request, language=candidates[0], candidates=())
    request = replace(request, candidates=candidates)
    if request.language != AUTO or "recognition" in request.pins:
        return request
    if any(_serves(e, AUTO, candidates) for e in available.of_kind("recognizer")):
        return request
    installed = available.languages()
    if len(installed) == 1 and not candidates:
        return replace(request, language=installed[0])
    raise no_detection(request, available)


def _aligners(available: Available, languages: Iterable[str]) -> dict[str, str]:
    """The aligner of each language: of one language before many, then the least memory."""
    out: dict[str, str] = {}
    ranked = sorted(available.of_kind("aligner"), key=lambda e: (len(e.languages) != 1, e.cost(), e.id))
    for language in languages:
        entry = next((e for e in ranked if e.covers(language)), None)
        if entry is not None:
            out[language] = entry.id
    return out


def _alignment(request: Request, routing: _Routing, available: Available, known: Callable[[str], bool]) -> Choice:
    mode = request.word_timings
    if mode == "off":
        return Choice(NOT_REQUESTED, mode=mode)
    # The languages whose recogniser gives no word timings itself. With detection, the
    # language is known only after it, so each language it may find needs its aligner
    # when word timings are required.
    wanted = [lang for lang in routing.languages if not available.entries[routing.model_for(lang)].native_word_timings]
    if not wanted:
        return Choice(IN_RECOGNITION, mode=mode)
    pinned = _pinned("alignment", "aligner", request, available, known)
    if pinned is not None:
        return _pinned_aligner(pinned, mode, routing, wanted, available)
    models = _aligners(available, wanted)
    missing = [lang for lang in wanted if lang not in models]
    if models and not (mode == "required" and missing):
        return Choice(PLANNED, mode=mode, rule="coverage", models=models)
    if mode == "required":
        raise _no_aligner(routing, missing)
    return Choice(UNAVAILABLE, mode=mode)


def _no_aligner(routing: _Routing, missing: list[str]) -> PlanRefused:
    if routing.language == AUTO:
        message = (
            "Word timings are required, and not every language detection may find has an installed "
            "aligner; give `language` or `language_candidates`."
        )
    else:
        message = "No installed aligner covers this language, and the recogniser gives no word timings."
    details = {"language": routing.language, "recognizer": routing.recognition.model, "uncovered": missing}
    return PlanRefused(ALIGNMENT_UNAVAILABLE, message, details)


def _pinned_aligner(
    pinned: ModelEntry, mode: str, routing: _Routing, wanted: list[str], available: Available
) -> Choice:
    if routing.language != AUTO:
        if not pinned.covers(routing.language):
            raise _unsupported(routing.language, available, pinned.id)
        return Choice(PLANNED, mode=mode, rule="pin", models={routing.language: pinned.id})
    # Detected: the pin serves the detected language when it is one of the aligner's.
    missing = [lang for lang in wanted if not pinned.covers(lang)]
    if mode == "required" and missing:
        raise _no_aligner(routing, missing)
    models = {lang: pinned.id for lang in wanted if pinned.covers(lang)}
    return Choice(PLANNED, mode=mode, rule="pin", models=models) if models else Choice(UNAVAILABLE, mode=mode)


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
    request = _resolved(request, available)
    routing = _recognition(request, available, rules, known)
    punctuates = all(available.entries[m].capability("punctuation", False) for m in routing.models())
    detected = routing.language == AUTO
    return Plan(
        language=routing.language,
        tier=request.tier,
        vad=_vad(available),
        language_id=routing.language_id,
        recognition=routing.recognition,
        alignment=_alignment(request, routing, available, known),
        diarization=_diarization(request, available, known),
        punctuation=Choice(IN_RECOGNITION) if punctuates else Choice(UNAVAILABLE),
        candidates=request.candidates if detected else (),
        code_switching=request.code_switching if detected else "off",
    )

"""The planner: pins, language coverage, deployment rules, the built-in order, aligners
per language, diarization and the refusals at submit."""

from __future__ import annotations

from typing import Any

import pytest

from specivo_speech.core.routing_rules import RoutingRule
from specivo_speech.pipeline import planner
from specivo_speech.pipeline.planner import Available, InvalidPlan, Plan, PlanRefused, Request
from specivo_speech.registry.catalogue import ModelEntry

MULTI = ("en", "th", "de")


def _entry(model_id: str, kind: str = "recognizer", **kw: Any) -> ModelEntry:
    memory = kw.pop("memory_mb", 1000)
    values: dict[str, Any] = {
        "id": model_id,
        "label": model_id,
        "kind": kind,
        "adapter": "fake",
        "devices": [{"device": "cpu", "compute_types": ["int8"], "memory_mb": memory}],
    }
    if kind == "recognizer":
        values["capabilities"] = {"word_timings": "none", "punctuation": True, "language_detection": True}
        values["languages"] = MULTI
    if kind == "aligner":
        values["languages"] = ("en",)
    return ModelEntry.model_validate({**values, **kw})


SMALL = _entry("small", tier="fast", memory_mb=500)
LARGE = _entry("large", tier="accurate", memory_mb=10_000)
THAI = _entry(
    "thai-large",
    tier="accurate",
    languages=("th",),
    capabilities={"word_timings": "none", "punctuation": True, "language_detection": False},
)
RUSSIAN = _entry("russian", languages=("ru",), capabilities={"word_timings": "native", "language_detection": False})
VAD = _entry("vad", kind="vad")
ALIGN_EN = _entry("align-en", kind="aligner")
ALIGN_TH = _entry("align-th", kind="aligner", languages=("th",))
DIARIZER = _entry("diarizer", kind="diarizer")
EVERYTHING = Available.of([SMALL, LARGE, THAI, RUSSIAN, VAD, ALIGN_EN, ALIGN_TH, DIARIZER])


def _plan(available: Available = EVERYTHING, rules: tuple[RoutingRule, ...] = (), **request: Any) -> Plan:
    request.setdefault("language", "en")
    return planner.plan(Request(**request), available, rules)


def _refused(**kw: Any) -> PlanRefused:
    with pytest.raises(PlanRefused) as raised:
        _plan(**kw)
    return raised.value


def test_the_requested_tier_and_else_the_nearest() -> None:
    plan = _plan(tier="accurate")
    assert (plan.recognizer, plan.recognition.rule) == ("large", "tier")
    assert (_plan(tier="fast").recognizer, _plan(tier="fast").recognition.rule) == ("small", "tier")
    nearest = _plan(tier="balanced")  # none is balanced: the nearer, the more accurate on a tie
    assert (nearest.recognizer, nearest.recognition.rule) == ("large", "tier:nearest")


def test_a_model_of_one_language_before_a_multilingual_one() -> None:
    assert _plan(language="th", tier="accurate").recognizer == "thai-large"


def test_a_deployment_rule_wins_and_one_that_cannot_run_is_passed_over() -> None:
    rules = (
        RoutingRule(language=("th",), tier="accurate", use="not-installed"),
        RoutingRule(language=("th",), use="small"),
    )
    plan = _plan(language="th", tier="accurate", rules=rules)
    assert (plan.recognizer, plan.recognition.rule) == ("small", "deployment[1]")
    assert _plan(language="en", rules=rules).recognizer == "large", "the rule is for Thai only"


def test_a_pin_is_used_or_refused_never_replaced() -> None:
    assert _plan(pins={"recognition": "small"}).recognition.rule == "pin"
    missing = _refused(pins={"recognition": "medium"})
    assert (missing.code, missing.details["model"]) == ("model_unavailable", "medium")
    assert set(missing.details["available"]) == {"small", "large", "thai-large", "russian"}
    wrong = _refused(language="th", pins={"recognition": "russian"})
    assert (wrong.code, wrong.details["model"]) == ("unsupported_language", "russian")
    other_kind = _refused(pins={"recognition": "vad"})
    assert other_kind.code == "model_unavailable"


def test_a_pinned_model_of_one_language_runs_its_language_on_auto() -> None:
    plan = _plan(language="auto", pins={"recognition": "thai-large"})
    assert (plan.language, plan.alignment.models) == ("th", {"th": "align-th"})


def test_a_language_nobody_covers_is_refused() -> None:
    refused = _refused(language="ja")
    assert (refused.code, refused.details["supported"]) == ("unsupported_language", ["de", "en", "ru", "th"])
    only_russian = Available.of([RUSSIAN, VAD])
    assert _plan(available=only_russian, language="auto").language == "ru", "auto: the one language installed"
    two = Available.of([RUSSIAN, THAI, VAD])
    refused = _refused(available=two, language="auto")
    assert (refused.code, refused.details["supported"], refused.details["reason"]) == (
        "unsupported_language",
        ["ru", "th"],
        "detection_unavailable",
    ), "a plain auto keeps the answer it had before detection options"
    segments = _refused(available=two, language="auto", code_switching="segments")
    assert segments.code == "language_detection_unavailable"


def test_the_aligner_of_the_language_and_the_word_timing_modes() -> None:
    assert _plan(language="th").alignment.models == {"th": "align-th"}
    assert _plan(language="ru").alignment.status == planner.IN_RECOGNITION
    assert _plan(word_timings="off").alignment.status == planner.NOT_REQUESTED
    assert _plan(language="de").alignment.status == planner.UNAVAILABLE
    refused = _refused(language="de", word_timings="required")
    assert refused.code == "alignment_unavailable"
    auto = _plan(language="auto").alignment
    assert auto.models == {"en": "align-en", "th": "align-th"}, "detected later: every language's aligner"
    assert _plan(pins={"alignment": "align-en"}).alignment.rule == "pin"
    assert _refused(pins={"alignment": "align-th"}).code == "unsupported_language"


def test_diarization_modes() -> None:
    assert _plan().diarization.model == "diarizer"
    assert _plan(diarization="off").diarization.status == planner.NOT_REQUESTED
    without = Available.of([SMALL, VAD])
    assert _plan(available=without).diarization.status == planner.UNAVAILABLE
    assert _refused(available=without, diarization="required").code == "diarization_unavailable"


def test_no_voice_activity_model_is_model_unavailable() -> None:
    assert _refused(available=Available.of([SMALL])).code == "model_unavailable"


def test_the_plan_round_trips_through_json() -> None:
    plan = _plan(language="th")
    data = plan.to_json()
    assert data["version"] == 1 and data["stages"]["recognition"]["model"] == plan.recognizer
    assert Plan.from_json(data) == plan
    assert set(plan.models()) == {"vad", "thai-large", "align-th", "diarizer"}
    with pytest.raises(InvalidPlan):
        Plan.from_json(None)
    with pytest.raises(InvalidPlan):
        Plan.from_json({"version": 1, "language": "en"})


def test_a_pinned_aligner_on_auto_serves_each_of_its_languages() -> None:
    auto = _plan(language="auto", pins={"alignment": "align-th"}).alignment
    assert (auto.rule, auto.models) == ("pin", {"th": "align-th"}), "keyed by the language detection may find"
    refused = _refused(language="auto", pins={"alignment": "align-th"}, word_timings="required")
    assert (refused.code, refused.details["uncovered"]) == ("alignment_unavailable", ["en", "de"])


def test_required_word_timings_on_auto_need_every_language_of_the_recogniser() -> None:
    refused = _refused(language="auto", word_timings="required")
    assert (refused.code, refused.details["uncovered"]) == ("alignment_unavailable", ["de"])
    assert "give `language`" in refused.message
    covered = Available.of([SMALL, VAD, ALIGN_EN, ALIGN_TH, _entry("align-de", kind="aligner", languages=("de",))])
    plan = _plan(available=covered, language="auto", word_timings="required")
    assert plan.alignment.models == {"en": "align-en", "th": "align-th", "de": "align-de"}


def test_the_plan_runs_the_language_code_the_recogniser_lists() -> None:
    plan = _plan(language="th-TH")
    assert (plan.language, plan.alignment.models) == ("th", {"th": "align-th"})
    regional = _entry("regional", languages=("en-GB",), tier="accurate")
    assert _plan(available=Available.of([regional, VAD]), language="en-GB").language == "en-GB"


def test_routing_rules_are_checked_against_the_catalogue() -> None:
    from specivo_speech.core.settings import ConfigurationError

    known = {e.id: e for e in (SMALL, VAD)}
    planner.check_rules((RoutingRule(language=("th",), use="small"),), known)
    with pytest.raises(ConfigurationError, match=r"ROUTING_RULES\[0\]: model 'smal' is not in the model catalogue"):
        planner.check_rules((RoutingRule(use="smal"),), known)
    with pytest.raises(ConfigurationError, match="is a vad, not a recognizer"):
        planner.check_rules((RoutingRule(use="vad"),), known)


def test_the_planner_ignores_licences_an_installed_opt_in_model_is_routed() -> None:
    """The licence opt-in happens at install; the planner routes what is installed."""
    from specivo_speech.registry import catalogue

    cat = catalogue.cached()
    french = cat.require("voxpopuli-base-10k-fr")
    assert french.licence.use == "non_commercial"
    available = Available.of(cat.require(i) for i in ("whisper-small", "silero-vad-v6", french.id))
    plan = planner.plan(Request(language="fr"), available, ())
    assert plan.alignment.models == {"fr": "voxpopuli-base-10k-fr"}

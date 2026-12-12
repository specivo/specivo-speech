"""The choice of the inference pool (``pipeline.pool_choice``), the ``INFERENCE_POOLS`` setting
and the names of the pools (``core.pools``). No database."""

from __future__ import annotations

from typing import Any

import pytest

from specivo_speech.core import pools
from specivo_speech.core.routing_rules import RoutingRule
from specivo_speech.core.settings_base import ConfigurationError
from specivo_speech.core.settings_pools import InferencePoolSettings
from specivo_speech.pipeline import planner, pool_choice
from specivo_speech.pipeline.planner import Available, Plan, PlanRefused, Request
from specivo_speech.pipeline.pool_choice import PoolModels
from specivo_speech.registry.catalogue import ModelEntry
from tests.test_planner import (
    ALIGN_EN,
    DIARIZER,
    EVERYTHING,
    LARGE,
    RUSSIAN,
    SMALL,
    THAI,
    VAD,
)

MEDIUM_TIER = SMALL.model_copy(update={"id": "medium", "tier": "balanced"})


def _pool(name: str, *entries: ModelEntry) -> PoolModels:
    return PoolModels(name, Available.of([*entries, VAD]), workers=1)


GPU = _pool("gpu", LARGE, ALIGN_EN, DIARIZER)
CPU = _pool("cpu", SMALL, ALIGN_EN)


def _choose(*among: PoolModels, rules: tuple[RoutingRule, ...] = (), **request: Any) -> Plan:
    request.setdefault("language", "en")
    return pool_choice.choose(Request(**request), among or (GPU, CPU), rules, lambda model: model in EVERYTHING.entries)


def _refused(*among: PoolModels, **kw: Any) -> PlanRefused:
    with pytest.raises(PlanRefused) as raised:
        _choose(*among, **kw)
    return raised.value


@pytest.mark.parametrize(
    "request_",
    [
        {"tier": "fast"},
        {"tier": "balanced"},
        {"language": "th", "tier": "accurate"},
        {"language": "auto"},
        {"language": "auto", "candidates": ("en", "th")},
        {"language": "ru", "pins": {"recognition": "russian"}},
        {"diarization": "required", "word_timings": "required"},
    ],
)
def test_one_pool_plans_exactly_as_the_planner(request_: dict[str, Any]) -> None:
    options: dict[str, Any] = {"language": "en", **request_}
    wanted = Request(**options)
    chosen = pool_choice.choose(wanted, [PoolModels("inference", EVERYTHING, 1)]).to_json()
    assert chosen.pop("pool") == "inference"
    assert chosen == planner.plan(wanted, EVERYTHING).to_json()


@pytest.mark.parametrize(
    "request_", [{"language": "ru"}, {"diarization": "required"}, {"pins": {"recognition": "large"}}]
)
def test_one_pool_refuses_exactly_as_the_planner(request_: dict[str, Any]) -> None:
    only = PoolModels("inference", Available.of([SMALL, VAD]), 1)
    wanted: dict[str, Any] = {"language": "en", **request_}
    with pytest.raises(PlanRefused) as direct:
        planner.plan(Request(**wanted), only.available, known=EVERYTHING.entries.__contains__)
    found = _refused(only, **wanted)
    assert (found.code, str(found), found.details) == (direct.value.code, str(direct.value), direct.value.details)


def test_the_nearest_tier_wins_over_the_order() -> None:
    assert _choose(tier="fast").pool == "cpu"
    assert _choose(tier="accurate").pool == "gpu"
    assert _choose(CPU, GPU, tier="accurate").pool == "gpu"


def test_the_order_decides_between_equals() -> None:
    both = [_pool("gpu", SMALL), _pool("cpu", SMALL)]
    assert _choose(*both, tier="fast").pool == "gpu"
    assert _choose(*reversed(both), tier="fast").pool == "cpu"
    # balanced lies between fast and accurate: the more accurate wins, as inside one pool
    assert _choose(CPU, GPU, tier="balanced").pool == "gpu"
    assert _choose(GPU, _pool("cpu", MEDIUM_TIER), tier="balanced").pool == "cpu"


def test_a_pin_goes_where_the_model_is() -> None:
    plan = _choose(tier="accurate", pins={"recognition": "small"})
    assert (plan.pool, plan.recognizer, plan.recognition.rule) == ("cpu", "small", "pin")


def test_a_rule_wins_over_the_tier_and_the_first_rule_over_the_second() -> None:
    to_small, to_large = RoutingRule(language="en", use="small"), RoutingRule(language="en", use="large")
    assert _choose(tier="accurate", rules=(to_small,)).pool == "cpu"
    assert _choose(tier="fast", rules=(to_large, to_small)).pool == "gpu"
    assert _choose(tier="accurate", rules=(to_small, to_large)).pool == "cpu"


def test_a_pool_that_lacks_what_is_required_is_no_candidate() -> None:
    assert _choose(tier="fast", diarization="required").pool == "gpu"
    assert _choose(tier="fast", diarization="preferred").pool == "cpu"  # preferred does not move it
    assert _choose(_pool("gpu", LARGE), CPU, tier="accurate", word_timings="required").pool == "cpu"


def test_the_language_decides_which_pools_can_run_it() -> None:
    among = (GPU, _pool("thai", THAI), _pool("cpu", RUSSIAN))
    assert _choose(*among, language="ru", tier="accurate").pool == "cpu"


def test_auto_never_goes_to_a_pool_that_assumes_its_one_language() -> None:
    thai = _pool("thai", THAI)
    assert _choose(thai, CPU, language="auto", tier="accurate").pool == "cpu"
    # alone, its language is the deployment's only one
    assert _choose(thai, language="auto").language == "th"
    # a pinned recogniser names its language
    assert _choose(thai, CPU, language="auto", pins={"recognition": "thai-large"}).pool == "thai"
    # two pools of one language each: nothing detects which it is
    found = _refused(thai, _pool("cpu", RUSSIAN), language="auto")
    assert (found.code, found.details["reason"]) == (planner.UNSUPPORTED_LANGUAGE, "detection_unavailable")


def test_a_refusal_names_what_all_pools_have() -> None:
    found = _refused(language="ja")
    with pytest.raises(PlanRefused) as together:
        planner.plan(Request(language="ja"), pool_choice.joined([GPU, CPU]))
    assert (found.code, found.details) == (together.value.code, together.value.details)


def test_models_that_are_only_in_different_pools_are_a_refusal_of_their_own() -> None:
    found = _refused(pins={"recognition": "small", "diarization": "diarizer"}, diarization="required")
    assert found.code == planner.MODEL_UNAVAILABLE
    assert found.details["reason"] == pool_choice.NO_SINGLE_POOL
    assert "no single worker pool" in str(found)


def test_the_refusal_is_of_the_pool_that_lacks_least_whatever_the_order() -> None:
    thai = _pool("thai", THAI)
    large = _pool("gpu", LARGE)
    others = (thai, large, _pool("align", RUSSIAN, DIARIZER))
    for among in (others, others[::-1]):
        found = _refused(*among, language="en", diarization="required")
        assert (found.code, found.details) == ("diarization_unavailable", {"reason": "no_single_pool"})


def test_the_refusal_of_no_single_pool_lists_the_languages_of_all() -> None:
    both = (_pool("a", THAI), _pool("b", RUSSIAN))
    found = _refused(*both, language="auto", candidates=("th", "ru"))
    assert found.details["supported"] == ["ru", "th"]
    # Thai in one pool, the rest of the request in none: each lacks the language itself
    split = (_pool("a", THAI), _pool("b", SMALL.model_copy(update={"languages": ("en",)})))
    found = _refused(*split, language="auto", candidates=("th", "en"))
    assert found.details["supported"] == ["en", "th"]


# -- pools that are away --------------------------------------------------------------


def _choose_away(*among: PoolModels, away: tuple[PoolModels, ...], **request: Any) -> Plan:
    request.setdefault("language", "en")
    return pool_choice.choose(Request(**request), among, known=EVERYTHING.entries.__contains__, away=away)


def test_what_only_a_pool_away_can_run_is_for_later() -> None:
    for request in ({"pins": {"recognition": "small"}}, {"pins": {"recognition": "small"}, "tier": "fast"}):
        with pytest.raises(pool_choice.PoolAway):
            _choose_away(GPU, away=(CPU,), **request)
    with pytest.raises(pool_choice.PoolAway):
        _choose_away(_pool("cpu", SMALL), away=(GPU,), diarization="required")


def test_a_pool_away_is_never_chosen() -> None:
    assert _choose_away(GPU, away=(CPU,), tier="fast").pool == "gpu"


def test_auto_waits_for_the_pool_that_detects() -> None:
    thai = _pool("thai", THAI)
    with pytest.raises(pool_choice.PoolAway):
        _choose_away(thai, away=(CPU,), language="auto")
    # two pools of one language, one away: nothing would detect it later either
    with pytest.raises(PlanRefused) as raised:
        _choose_away(thai, away=(_pool("cpu", RUSSIAN),), language="auto")
    assert raised.value.details["reason"] == "detection_unavailable"


def test_what_no_pool_can_ever_run_is_refused() -> None:
    with pytest.raises(PlanRefused) as raised:
        _choose_away(GPU, away=(CPU,), pins={"recognition": "no-such-model"})
    # a model of the pool away cannot be pinned now
    assert (raised.value.code, raised.value.details["available"]) == ("model_unavailable", ["large"])


# -- ties -----------------------------------------------------------------------------


def test_local_before_remote_at_the_same_tier() -> None:
    remote = SMALL.model_copy(
        update={"id": "remote-fast", "location": "remote", "vendor": "example-cloud", "devices": ()}
    )
    among = (_pool("cloud", remote), _pool("cpu", SMALL))
    assert _choose(*among, tier="fast").pool == "cpu"
    assert _choose(_pool("cloud", remote), GPU, tier="fast").pool == "cloud"  # the tier comes first


def test_a_preferred_stage_decides_between_equals() -> None:
    bare, aligned = _pool("a", SMALL), _pool("b", SMALL, ALIGN_EN)
    full = _pool("c", SMALL, ALIGN_EN, DIARIZER)
    assert _choose(bare, aligned, tier="fast").pool == "b"
    assert _choose(bare, aligned, full, tier="fast").pool == "c"
    assert _choose(bare, aligned, tier="fast", word_timings="off").pool == "a"


def test_the_plan_keeps_its_pool() -> None:
    stored = _choose(tier="fast").to_json()
    assert stored["pool"] == "cpu" and Plan.from_json(stored).pool == "cpu"
    assert pools.planned(stored) == "cpu"


def test_a_plan_without_a_pool_means_inference() -> None:
    old = planner.plan(Request(language="en"), EVERYTHING).to_json()
    assert "pool" not in old and Plan.from_json(old).pool is None
    for plan in (old, None, {}, {"pool": ""}, {"pool": 7}):
        assert pools.planned(plan) == "inference"


# -- names and the setting -----------------------------------------------------------


def test_the_default_is_the_one_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INFERENCE_POOLS", raising=False)
    assert InferencePoolSettings().planned_pools() == (pools.InferencePool("inference"),)
    monkeypatch.setenv("INFERENCE_POOLS", "")  # empty is the default, as for every setting
    assert InferencePoolSettings().inference_pool_names() == ("inference",)


def test_the_setting_in_order_with_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INFERENCE_POOLS", " gpu:on_demand , cpu ")
    s = InferencePoolSettings()
    assert s.planned_pools() == (pools.InferencePool("gpu", on_demand=True), pools.InferencePool("cpu"))
    assert s.inference_pool_names() == ("gpu", "cpu")


@pytest.mark.parametrize(
    ("value", "says"),
    [
        (",", "not a pool name"),
        ("gpu,", "not a pool name"),
        ("GPU", "not a pool name"),
        ("gpu-a", "not a pool name"),
        ("a" * 41, "not a pool name"),
        ("gpu,cpu,gpu:on_demand", "'gpu' is named twice"),
        ("media,gpu", "'media' is reserved"),
        ("conversion", "reserved"),
        ("edit", "reserved"),
        ("realtime:on_demand", "reserved"),
        ("gpu:ondemand", "unknown flag"),
        ("gpu:", "unknown flag"),
        ("gpu:on_demand:on_demand", "unknown flag"),
    ],
)
def test_a_wrong_setting_is_refused(monkeypatch: pytest.MonkeyPatch, value: str, says: str) -> None:
    monkeypatch.setenv("INFERENCE_POOLS", value)
    with pytest.raises(ConfigurationError, match="INFERENCE_POOLS") as raised:
        InferencePoolSettings()
    assert says in str(raised.value)


def test_the_local_profile_keeps_its_one_pool() -> None:
    from specivo_speech.core import settings_local

    assert settings_local._FORCED["INFERENCE_POOLS"] == "inference"


def test_the_job_types_of_any_inference_pool() -> None:
    assert pools.job_types_in(pools.ALL) == [
        ("transcription", "media"),
        ("transcription", "inference"),
        ("conversion", "media"),
        ("edit", "media"),
    ]
    assert pools.job_types_in(("gpu",)) == [("transcription", "gpu")]
    assert pools.ends_in("transcription", "gpu") and not pools.ends_in("transcription", "media")
    assert pools.ends_in("edit", "media")

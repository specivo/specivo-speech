"""Which inference pool runs a transcription, decided at submit. Added in 0.4.0.

One worker runs every stage of a job, so the planner plans the request for each pool on that
pool's models alone (``pipeline.planner``), and the best match among the pools that can run it
wins:

1. a pinned recogniser, or the first deployment rule that applies (a lower rule number wins);
2. the nearest tier of the recogniser (the more accurate one on a tie, as inside a pool);
3. a local recogniser before a remote one (as inside a pool);
4. the fewer stages that are ``preferred`` and unavailable;
5. the order of the pools (``INFERENCE_POOLS``).

With one pool this is the planner's own answer. A pool that is away (configured, not started on
demand, and without a live worker) is never chosen, but the models its last worker had still
count: a request only they can run is ``PoolAway`` (retry later) instead of a refusal, and their
languages keep ``auto`` from taking another pool's one language for granted. When no pool can run
the request, the refusal is the one the models of all pools together give, or, when each model is
there but in different pools, that of the pool that got furthest, with ``reason: no_single_pool``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace

from specivo_speech.core.routing_rules import RoutingRule
from specivo_speech.pipeline import planner
from specivo_speech.pipeline.planner import Available, Plan, PlanRefused, Request

NO_SINGLE_POOL = "no_single_pool"


class PoolAway(Exception):
    """Only a pool whose workers are all away can run the request: retry later."""


@dataclass(frozen=True)
class PoolModels:
    """One inference pool and the models a job of it can use. ``workers``: its live ones; 0 for
    one without any, whose models are then those of its last worker."""

    name: str
    available: Available
    workers: int = 0


def joined(pools: Iterable[PoolModels]) -> Available:
    """The models of all the pools together."""
    return Available.of(e for pool in pools for e in pool.available.entries.values())


def _match(found: Plan, available: Available, request: Request) -> tuple:
    """How well a pool's plan fits (smaller is better): steps 1 to 4 of the module's order."""
    rule = found.recognition.rule or ""
    deployment = re.fullmatch(r"deployment\[(\d+)\]", rule)
    rank = float("inf")
    if rule == "pin":
        rank = -1
    elif deployment is not None:
        rank = int(deployment[1])
    recognizer = available.entries[found.recognizer]
    missing = [stage for stage in (found.alignment, found.diarization) if stage.status == planner.UNAVAILABLE]
    return rank, planner.tier_distance(recognizer, request.tier), recognizer.location != "local", len(missing)


# How far the planner got before it refused, by the stage of the refusal (its ``details``).
_STAGES = ("recognition", "vad", "alignment", "diarization")
_STAGE_OF = {planner.ALIGNMENT_UNAVAILABLE: "alignment", planner.DIARIZATION_UNAVAILABLE: "diarization"}


def _progress(refused: PlanRefused) -> tuple[int, str, str]:
    """Larger: the pool lacks less. The language comes first, then the stages in their order;
    the rest only makes the pick independent of the order of the pools."""
    stage = _STAGE_OF.get(refused.code) or refused.details.get("stage")
    return _STAGES.index(stage) if stage in _STAGES else -1, refused.code, repr(sorted(refused.details.items()))


@dataclass(frozen=True)
class _Choice:
    """One request against the pools of a deployment."""

    request: Request
    pools: Sequence[PoolModels]
    away: Sequence[PoolModels]
    rules: Sequence[RoutingRule]
    known: Callable[[str], bool]
    everything: Available  # the models of every pool, also of those away

    def plan(self, available: Available) -> Plan:
        return planner.plan(self.request, available, self.rules, self.known)

    def plan_for(self, pool: PoolModels) -> Plan:
        found = self.plan(pool.available)
        request = self.request
        detects = request.language == planner.AUTO and not request.candidates and "recognition" not in request.pins
        if detects and found.language != planner.AUTO and len(self.everything.languages()) > 1:
            # Without a detector the planner takes a deployment's one language for granted:
            # wrong for a pool of one language next to pools of others.
            raise planner.no_detection(request, self.everything)
        return replace(found, pool=pool.name)

    def tried(self, pools: Sequence[PoolModels]) -> tuple[list[tuple[PoolModels, Plan]], list[PlanRefused]]:
        plans: list[tuple[PoolModels, Plan]] = []
        refusals: list[PlanRefused] = []
        for pool in pools:
            try:
                plans.append((pool, self.plan_for(pool)))
            except PlanRefused as exc:
                refusals.append(exc)
        return plans, refusals

    def refusal(self, refusals: Sequence[PlanRefused]) -> PlanRefused:
        """The refusal of a request that no pool can run; ``refusals``: each pool's own."""
        if len(refusals) == 1:
            return refusals[0]
        try:
            self.plan(self.everything)
        except PlanRefused as exc:
            if "available" in exc.details:  # what can be pinned now: not the models of a pool away
                present = joined(self.pools).entries
                exc.details["available"] = [m for m in exc.details["available"] if m in present]
            return exc
        closest = max(refusals, key=_progress)
        details = {"reason": NO_SINGLE_POOL, **closest.details}
        if "supported" in details:
            details["supported"] = self.everything.languages()
        message = "The models this request needs are installed, but no single worker pool has all of them."
        return PlanRefused(closest.code, message, details)


def choose(
    request: Request,
    pools: Sequence[PoolModels],
    rules: Sequence[RoutingRule] = (),
    known: Callable[[str], bool] = lambda _id: False,
    away: Sequence[PoolModels] = (),
) -> Plan:
    """The plan of ``request`` in the best of ``pools`` (at least one; its name is the plan's
    ``pool``), or ``PlanRefused``; ``PoolAway`` when only a pool of ``away`` could run it."""
    choice = _Choice(request, pools, away, rules, known, everything=joined([*pools, *away]))
    plans, refusals = choice.tried(pools)
    if plans:
        # ``min`` keeps the first of equals: the order of the pools.
        return min(plans, key=lambda item: _match(item[1], item[0].available, request))[1]
    later, of_away = choice.tried(away)
    if later:
        raise PoolAway
    raise choice.refusal([*refusals, *of_away])

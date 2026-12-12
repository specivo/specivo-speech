"""Which inference pool runs a transcription, decided at submit. Added in 0.4.0.

One worker runs every stage of a job, so the planner plans the request for each pool on that
pool's models alone (``pipeline.planner``), and the best match among the pools that can run it
wins:

1. a pinned recogniser, or the first deployment rule that applies (a lower rule number wins);
2. the nearest tier of the recogniser (the more accurate one on a tie, as inside a pool);
3. the order of the pools (``INFERENCE_POOLS``).

With one pool this is the planner's own answer. When no pool can run the request, the refusal
is the one the models of all pools together give (so its lists name all of them), or, when
each model is there but in different pools, the first pool's with ``reason: no_single_pool``.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

from specivo_speech.core.routing_rules import RoutingRule
from specivo_speech.pipeline import planner
from specivo_speech.pipeline.planner import Available, Plan, PlanRefused, Request

NO_SINGLE_POOL = "no_single_pool"


@dataclass(frozen=True)
class PoolModels:
    """One inference pool a job can be planned for. ``workers``: its live ones; 0 for a pool
    started on demand, whose models are then those of its last worker."""

    name: str
    available: Available
    workers: int = 0


def joined(pools: Sequence[PoolModels]) -> Available:
    """The models of all the pools together."""
    return Available.of(e for pool in pools for e in pool.available.entries.values())


def _match(found: Plan, available: Available, request: Request) -> tuple[float, tuple[int, int]]:
    """How well a pool's plan fits (smaller is better): the rule that chose the recogniser,
    then the distance of its tier."""
    rule = found.recognition.rule or ""
    deployment = re.fullmatch(r"deployment\[(\d+)\]", rule)
    rank = float("inf")
    if rule == "pin":
        rank = -1
    elif deployment is not None:
        rank = int(deployment[1])
    return rank, planner.tier_distance(available.entries[found.recognizer], request.tier)


def _plan_for(
    request: Request,
    pool: PoolModels,
    everything: Available,
    rules: Sequence[RoutingRule],
    known: Callable[[str], bool],
) -> Plan:
    found = planner.plan(request, pool.available, rules, known)
    wants_detection = request.language == planner.AUTO and not request.candidates and "recognition" not in request.pins
    if wants_detection and found.language != planner.AUTO and len(everything.languages()) > 1:
        # Without a detector the planner takes a deployment's one language for granted: wrong
        # for a pool of one language next to pools of others.
        raise planner.no_detection(request, pool.available)
    return replace(found, pool=pool.name)


def _refusal(
    request: Request,
    pools: Sequence[PoolModels],
    first: PlanRefused,
    rules: Sequence[RoutingRule],
    known: Callable[[str], bool],
) -> PlanRefused:
    """The refusal of a request that none of ``pools`` can run; ``first``: the first pool's."""
    if len(pools) == 1:
        return first
    try:
        planner.plan(request, joined(pools), rules, known)
    except PlanRefused as exc:
        return exc
    message = "The models this request needs are installed, but no single worker pool has all of them."
    return PlanRefused(first.code, message, {**first.details, "reason": NO_SINGLE_POOL})


def choose(
    request: Request,
    pools: Sequence[PoolModels],
    rules: Sequence[RoutingRule] = (),
    known: Callable[[str], bool] = lambda _id: False,
) -> Plan:
    """The plan of ``request`` in the best of ``pools`` (at least one; its name is the plan's
    ``pool``), or ``PlanRefused``."""
    everything = joined(pools)
    plans: list[tuple[PoolModels, Plan]] = []
    refusals: list[PlanRefused] = []
    for pool in pools:
        try:
            plans.append((pool, _plan_for(request, pool, everything, rules, known)))
        except PlanRefused as exc:
            refusals.append(exc)
    if not plans:
        raise _refusal(request, pools, refusals[0], rules, known)
    # ``min`` keeps the first of equals: the order of the pools.
    return min(plans, key=lambda item: _match(item[1], item[0].available, request))[1]

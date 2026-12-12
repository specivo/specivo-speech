"""The check of the inference pools (added in 0.4.0): the pools the API plans jobs for
(``INFERENCE_POOLS``) against the pools the workers claim from (``WORKER_POOLS``)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from sqlalchemy import Connection

from specivo_speech.core.error_text import safe_error
from specivo_speech.core.pools import INFERENCE, MEDIA, ON_DEMAND, InferencePool
from specivo_speech.doctor import Result, failed, passed, warned

NAME = "inference_pools"


def check(conn: Connection, configured: Sequence[InferencePool]) -> Result:
    from specivo_speech.store.repos import workers
    from specivo_speech.store.rows import pool_names

    live: dict[str, int] = {}
    for pools, _ids in workers.installed_models(conn, workers.LIVE_WORKER_SECS):
        for name in pool_names(pools):
            live[name] = live.get(name, 0) + 1
    idle = [pool.name for pool in configured if pool.on_demand and pool.name not in live]
    last = {name: found for name in idle if (found := workers.last_installed(conn, name)) is not None}
    return judge(configured, live, last)


def unreadable(exc: Exception) -> Result:
    """The worker rows could not be read: this check fails, the others still run."""
    return failed(NAME, f"the workers could not be read: {safe_error(exc)}")


def judge(configured: Sequence[InferencePool], live: Mapping[str, int], last: Mapping[str, Sequence[str]]) -> Result:
    """``live``: the live workers of each pool; ``last``: the models of the last worker of each
    pool on demand that has none."""
    stray = sorted(set(live) - {pool.name for pool in configured} - {MEDIA})
    if tuple(configured) == (InferencePool(INFERENCE),) and not live:
        # Nothing was split, so nothing can disagree: a deployment that is being started, or
        # whose only worker is started on demand.
        return passed(NAME, f"one pool, {INFERENCE} (the default); no inference worker is running now")
    notes: list[str] = []
    problems: list[str] = []
    for pool in configured:
        if pool.name in live:
            notes.append(f"{pool.name}: {live[pool.name]} live")
        elif pool.name in last:
            notes.append(f"{pool.name}: on demand, its last worker had {len(last[pool.name])} models")
        elif pool.on_demand:
            problems.append(f"{pool.name}: never had a worker; start one once, so that its models are known")
        else:
            problems.append(
                f"{pool.name}: no live worker, so no job is planned for it (mark it {pool.name}:{ON_DEMAND} in "
                "INFERENCE_POOLS when its machine is started for waiting jobs, remove it when it is gone)"
            )
    if stray:
        names = ", ".join(stray)
        problems.append(f"workers claim from {names}, which INFERENCE_POOLS does not name: no new job goes there")
    if problems:
        return warned(NAME, "; ".join([*problems, *notes]))
    return passed(NAME, "; ".join(notes))

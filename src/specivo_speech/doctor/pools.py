"""The check of the inference pools (added in 0.4.0): the pools the API plans jobs for
(``INFERENCE_POOLS``) against the pools the workers claim from (``WORKER_POOLS``)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from sqlalchemy import Connection

from specivo_speech.core.pools import MEDIA, InferencePool
from specivo_speech.doctor import Result, passed, warned

NAME = "inference_pools"


def probe(conn: Connection, configured: Sequence[InferencePool]) -> Result:
    from specivo_speech.store.repos import workers
    from specivo_speech.store.rows import pool_names

    live: dict[str, int] = {}
    for pools, _ids in workers.installed_models(conn, workers.LIVE_WORKER_SECS):
        for name in pool_names(pools):
            live[name] = live.get(name, 0) + 1
    idle = [pool.name for pool in configured if pool.on_demand and pool.name not in live]
    last = {name: found for name in idle if (found := workers.last_installed(conn, name)) is not None}
    return judge(configured, live, last)


def judge(configured: Sequence[InferencePool], live: Mapping[str, int], last: Mapping[str, Sequence[str]]) -> Result:
    """``live``: the live workers of each pool; ``last``: the models of the last worker of each
    pool on demand that has none."""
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
            problems.append(f"{pool.name}: no live worker, so no job is planned for it")
    stray = sorted(set(live) - {pool.name for pool in configured} - {MEDIA})
    if stray:
        problems.append(
            f"workers claim from {', '.join(stray)}, which INFERENCE_POOLS does not name: no new job goes there"
        )
    if problems:
        return warned(NAME, "; ".join([*problems, *notes]))
    return passed(NAME, "; ".join(notes))

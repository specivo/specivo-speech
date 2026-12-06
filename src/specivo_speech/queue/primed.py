"""The queue's series of a daemon, created at 0 when it starts (``core.metrics.prime``).

Per job type and pool the daemon claims from (``core.pools.JOB_TYPE_POOLS``): claims,
queue waits, job durations, jobs finished (``store.tables.FINISHED_STATUSES``) and failed
attempts by the codes a client can see (``queue.failures``); per pool: hand-backs, lease
losses and retries. A failure is primed with the outcomes it usually has: the pool's
generic code (``transcription_failed``, ``media_failed``) retries and ends the job, every
other code ends it. Other combinations (a cancel during a failure) appear when they occur.
"""

from __future__ import annotations

from collections.abc import Sequence

from specivo_speech.core import metrics, pools
from specivo_speech.core.errors import MEDIA_FAILED, MEDIA_REFUSALS
from specivo_speech.queue.failures import GENERIC_FAILURE, RETRY, WORKER_CRASHED, known_failure_codes
from specivo_speech.stages.errors import STAGE_FAILURES
from specivo_speech.store.tables import FINISHED_STATUSES

FAILED = "failed"  # the status of a job that failed for good


def _failure_codes(pool: str) -> tuple[str, list[str]]:
    """(the pool's generic code, every other code a failed job of the pool can carry)."""
    generic, own = (
        (MEDIA_FAILED[0], list(MEDIA_REFUSALS)) if pool == pools.MEDIA else (GENERIC_FAILURE[0], list(STAGE_FAILURES))
    )
    others = dict.fromkeys([*own, *known_failure_codes(), str(WORKER_CRASHED["code"])])
    others.pop(generic, None)
    return generic, list(others)


def _failures(kind: str, pool: str) -> list[tuple[str, str, str, str]]:
    generic, others = _failure_codes(pool)
    return [(kind, pool, generic, RETRY), (kind, pool, generic, FAILED)] + [(kind, pool, c, FAILED) for c in others]


def prime_metrics(worker_pools: Sequence[str]) -> None:
    """The series of the job types and pools a daemon of ``worker_pools`` runs."""
    pairs = pools.job_types_in(worker_pools)
    metrics.prime(metrics.QUEUE_WAIT, pairs)
    metrics.prime(metrics.JOB_SECONDS, pairs)
    metrics.prime(metrics.JOBS_FINISHED, [(kind, status, pool) for kind, pool in pairs for status in FINISHED_STATUSES])
    metrics.prime(metrics.JOB_FAILURES, [row for kind, pool in pairs for row in _failures(kind, pool)])
    metrics.prime(metrics.JOB_CLAIMS, [(pool, aged) for pool in worker_pools for aged in ("true", "false")])
    for counter in (metrics.HANDBACKS, metrics.LEASE_LOSSES, metrics.RETRIES):
        metrics.prime(counter, [(pool,) for pool in worker_pools])

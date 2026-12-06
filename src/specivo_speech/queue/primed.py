"""The queue's series of a daemon, created at 0 when it starts (``core.metrics.prime``).

Per job type and pool the daemon claims from (``core.pools.JOB_TYPE_POOLS``): claims,
queue waits, job durations, jobs finished (``store.tables.FINISHED_STATUSES``; ``succeeded``
only in the job type's last pool: a transcription leaves ``media`` by a hand-over) and
failed attempts by the codes a client can see (``queue.failures``) with the outcomes each
can have; per pool: hand-backs and retries. Lease recovery's series cover every pool
(``queue.recovery.prime_metrics``). A cancel during a failure appears when it occurs.
"""

from __future__ import annotations

from collections.abc import Sequence

from specivo_speech.core import metrics, pools
from specivo_speech.core.errors import MEDIA_FAILED, MEDIA_REFUSALS
from specivo_speech.queue import recovery
from specivo_speech.queue.claims import aged_label
from specivo_speech.queue.failures import GENERIC_FAILURE, RETRY, WORKER_CRASHED, known_failure_outcomes
from specivo_speech.stages.errors import STAGE_FAILURES
from specivo_speech.store.tables import FINISHED_STATUSES

FAILED = "failed"  # the status of a job that failed for good
SUCCEEDED = "succeeded"


def failure_outcomes(pool: str) -> dict[str, tuple[str, ...]]:
    """Every code a failed attempt of a job in ``pool`` can carry, with its outcomes: the
    pool's generic code is retried and ends the job; a refusal or a stage's permanent code
    ends it; the known failures as ``queue.failures`` judges them."""
    generic, own = (MEDIA_FAILED[0], MEDIA_REFUSALS) if pool == pools.MEDIA else (GENERIC_FAILURE[0], STAGE_FAILURES)
    found: dict[str, tuple[str, ...]] = {code: (FAILED,) for code in own}
    found[str(WORKER_CRASHED["code"])] = (FAILED,)
    for code, outcomes in known_failure_outcomes(pool).items():
        found[code] = tuple(dict.fromkeys(found.get(code, ()) + outcomes))
    found[generic] = (RETRY, FAILED)
    return found


def _endings(kind: str, pool: str) -> list[str]:
    last = pools.JOB_TYPE_POOLS[kind][-1] == pool
    return [status for status in FINISHED_STATUSES if last or status != SUCCEEDED]


def prime_metrics(worker_pools: Sequence[str]) -> None:
    """The series of the job types and pools a daemon of ``worker_pools`` runs."""
    pairs = pools.job_types_in(worker_pools)
    metrics.prime(metrics.QUEUE_WAIT, pairs)
    metrics.prime(metrics.JOB_SECONDS, pairs)
    metrics.prime(
        metrics.JOBS_FINISHED, [(kind, status, pool) for kind, pool in pairs for status in _endings(kind, pool)]
    )
    metrics.prime(
        metrics.JOB_FAILURES,
        [
            (kind, pool, code, outcome)
            for kind, pool in pairs
            for code, outcomes in failure_outcomes(pool).items()
            for outcome in outcomes
        ],
    )
    metrics.prime(metrics.JOB_CLAIMS, [(pool, aged_label(aged)) for pool in worker_pools for aged in (True, False)])
    for counter in (metrics.HANDBACKS, metrics.RETRIES):
        metrics.prime(counter, [(pool,) for pool in worker_pools])
    recovery.prime_metrics()

"""The queue's timings and limits as one value, made from the daemon's settings."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass

from specivo_speech.core import pools as pools_
from specivo_speech.core.settings import QueueSettings


@dataclass(frozen=True)
class QueueConfig:
    # The pools this worker claims from.
    pools: tuple[str, ...] = pools_.DEFAULT_WORKER_POOLS
    # How long a claimed job stays ours without a heartbeat, and how often we beat.
    lease_secs: float = 90
    heartbeat_secs: float = 30
    # How often the housekeeping loop returns jobs with an expired lease.
    sweep_secs: float = 15
    # Lease losses (worker deaths) after which a job fails as poison.
    max_lease_losses: int = 3
    # Every worker of the deployment is a thread of this process (the local profile): a job one
    # of them works on is never taken from it, however old its lease (``recovery.IN_HAND``).
    only_process: bool = False
    # Transient failures: backoff_secs * 2**(earlier failures), at most backoff_max_secs,
    # minus up to backoff_jitter of it at random.
    backoff_secs: float = 60
    backoff_max_secs: float = 1800
    backoff_jitter: float = 0.2
    # SIGTERM: how long the current job may run on before it is handed back.
    shutdown_grace_secs: float = 30
    # ... plus this for a job that is already storing its result.
    finish_grace_secs: float = 10
    # The housekeeping loop deletes worker rows stopped or silent this long.
    worker_rows_keep_secs: float = 7 * 86400
    # Wake-ups: LISTEN for new jobs (off behind a transaction pooler); poll interval.
    listen: bool = True
    poll_secs: float = 5
    # Affinity in the claim (see store.repos.claiming.Affinity); 0 turns it off.
    affinity_max_skip_secs: float = 120
    affinity_window: int = 32
    # Ageing in the claim: one priority step per this many seconds claimable (0: off),
    # and the running jobs of one tenant per pool (0: no limit; see ClaimPolicy).
    aging_secs: float = 30 * 60
    max_running_per_tenant: int = 0
    # Tenant turns in the media pool: how many served tenants a worker remembers (0: off;
    # see store.repos.claiming.Turns).
    tenant_turns: int = 8

    @classmethod
    def from_settings(cls, s: QueueSettings) -> QueueConfig:
        return cls(
            pools=s.pools(),
            lease_secs=s.job_lease_secs,
            heartbeat_secs=s.job_heartbeat_secs,
            sweep_secs=s.job_sweep_secs,
            max_lease_losses=s.max_lease_losses,
            backoff_secs=s.retry_backoff_secs,
            backoff_max_secs=s.retry_backoff_max_secs,
            backoff_jitter=s.retry_backoff_jitter,
            shutdown_grace_secs=s.worker_shutdown_grace_secs,
            finish_grace_secs=s.worker_finish_grace_secs,
            worker_rows_keep_secs=s.worker_rows_keep_days * 86400,
            listen=s.listens(),
            poll_secs=s.queue_poll_secs,
            affinity_max_skip_secs=s.claim_affinity_max_skip_secs,
            affinity_window=s.claim_affinity_window,
            aging_secs=s.priority_aging_minutes * 60,
            max_running_per_tenant=s.tenant_max_running_jobs,
            tenant_turns=s.claim_tenant_turns,
        )

    def backoff_for(self, earlier_failures: int, rand: Callable[[], float] = random.random) -> float:
        """Seconds before the attempt after ``earlier_failures`` failed ones.

        The full delay doubles per failure up to the cap; jitter takes a random share of
        up to ``backoff_jitter`` off it, so jobs that failed together do not all come
        back in the same second. Never more than the cap.
        """
        full = min(self.backoff_max_secs, self.backoff_secs * (2 ** max(0, earlier_failures)))
        return round(full * (1 - self.backoff_jitter * rand()), 3)

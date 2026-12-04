"""Retries inside a stage: only for ``TransientStageError``, stop-aware between tries."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass

from specivo_speech.stages.errors import TransientStageError


@dataclass(frozen=True)
class RetryPolicy:
    """``tries`` in all (the first included); the wait before try ``n + 1`` is
    ``base_secs * 2**(n - 1)`` with up to ``jitter`` of it added at random, capped at
    ``max_secs``. A ``retry_after`` from the remote side replaces the computed wait (also
    capped)."""

    tries: int = 3
    base_secs: float = 2.0
    max_secs: float = 60.0
    jitter: float = 0.5

    def __post_init__(self) -> None:
        if self.tries < 1:
            raise ValueError("RetryPolicy.tries must be at least 1")

    def delay(self, failed_tries: int, error: TransientStageError, rand: Callable[[], float] = random.random) -> float:
        if error.retry_after is not None:
            return min(max(error.retry_after, 0.0), self.max_secs)
        base = self.base_secs * 2 ** (failed_tries - 1)
        return min(base * (1 + self.jitter * rand()), self.max_secs)

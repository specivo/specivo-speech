"""Worker pools: a job is claimed only by the workers of its ``pool``.

A transcription job starts in ``media`` (ffmpeg: probe and prepare the upload; no
model) and is handed over to an inference pool (the model; no ffmpeg) once its recognition
audio exists. A job that already has recognition audio starts in the inference pool.

Every pool except ``media`` is an inference pool. A deployment has one, ``inference``, unless
``INFERENCE_POOLS`` on the API names others (added in 0.4.0: ``gpu:on_demand,cpu``). The
planner then picks one pool per job (``pipeline.pool_choice``) and the job's plan keeps it
(``planned``).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MEDIA = "media"
INFERENCE = "inference"

# A pool name: also part of the notification channel ``speech_jobs_<pool>``.
POOL_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,39}$"

# A job that moved between pools this often fails (``handover_limit``) instead of
# moving again: two workers handing it to each other forever is a bug, not progress.
MAX_HANDOVERS = 4

# The pools a worker claims from unless ``WORKER_POOLS`` says otherwise: both, so one
# daemon runs a job from upload to transcript.
DEFAULT_WORKER_POOLS = (INFERENCE, MEDIA)
# The built-in pools.
ALL = (INFERENCE, MEDIA)

# The job types, and the kind of pool each runs in: a transcription in both (``media``
# prepares the upload, an inference pool transcribes it), a conversion and an edit only in
# ``media``. ``INFERENCE`` stands for every inference pool here (``kind_of``).
TRANSCRIPTION = "transcription"
CONVERSION = "conversion"
EDIT = "edit"
JOB_TYPE_POOLS: dict[str, tuple[str, ...]] = {TRANSCRIPTION: (MEDIA, INFERENCE), CONVERSION: (MEDIA,), EDIT: (MEDIA,)}


def kind_of(pool: str) -> str:
    """``MEDIA`` for the media pool, ``INFERENCE`` for every other pool."""
    return MEDIA if pool == MEDIA else INFERENCE


def process_name(worker_pools: Sequence[str]) -> str:
    """What a worker of ``worker_pools`` calls itself in its metrics, log lines and spans:
    ``media`` (the media pool alone), ``daemon`` (inference pools alone) or ``daemon+media``."""
    kinds = {kind_of(pool) for pool in worker_pools}
    if kinds == {MEDIA}:
        return "media"
    return "daemon+media" if MEDIA in kinds else "daemon"


def job_types_in(worker_pools: Sequence[str]) -> list[tuple[str, str]]:
    """The (job type, pool) pairs a worker of ``worker_pools`` can run."""
    return [
        (kind, pool)
        for kind, where in JOB_TYPE_POOLS.items()
        for stage in where
        for pool in dict.fromkeys(worker_pools)
        if kind_of(pool) == stage
    ]


def ends_in(job_type: str, pool: str) -> bool:
    """A job of this type can succeed in ``pool`` (its last one; before it, it is handed over)."""
    return JOB_TYPE_POOLS[job_type][-1] == kind_of(pool)


# -- INFERENCE_POOLS -----------------------------------------------------------------

ON_DEMAND = "on_demand"
# Names that mean something else in the queue, the worker rows or the metrics.
RESERVED = frozenset({MEDIA, TRANSCRIPTION, CONVERSION, EDIT, "housekeeper", "realtime", "local"})


@dataclass(frozen=True)
class InferencePool:
    """One pool of ``INFERENCE_POOLS``. ``on_demand``: its machine is started when work waits,
    so a job is planned on the models its last worker had while none of its workers lives."""

    name: str
    on_demand: bool = False

    def __str__(self) -> str:
        return f"{self.name}:{ON_DEMAND}" if self.on_demand else self.name


def _parse_one(item: str) -> InferencePool:
    name, *flags = (part.strip() for part in item.split(":"))
    if re.fullmatch(POOL_NAME_PATTERN, name) is None:
        raise ValueError(f"'{name}' is not a pool name (a-z, 0-9, _, starting with a letter, at most 40 characters)")
    if name in RESERVED:
        raise ValueError(f"'{name}' is reserved and cannot name an inference pool")
    if flags not in ([], [ON_DEMAND]):
        raise ValueError(f"'{name}' has an unknown flag; the only one is {name}:{ON_DEMAND}")
    return InferencePool(name, on_demand=bool(flags))


def parse_inference_pools(value: str) -> tuple[InferencePool, ...]:
    """The pools of ``INFERENCE_POOLS``, in order of preference; ``ValueError`` says what is wrong."""
    found = tuple(_parse_one(item) for item in value.split(","))
    names = [pool.name for pool in found]
    twice = next((name for name in names if names.count(name) > 1), None)
    if twice is not None:
        raise ValueError(f"'{twice}' is named twice")
    return found


def planned(plan: Any) -> str:
    """The inference pool a stored plan (``jobs.plan``) chose; ``inference`` for a plan
    without one (a job made before plans named their pool)."""
    name = plan.get("pool") if isinstance(plan, Mapping) else None
    return name if isinstance(name, str) and name else INFERENCE

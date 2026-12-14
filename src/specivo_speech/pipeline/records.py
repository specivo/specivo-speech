"""A job's stage records: what each stage did, as the job row keeps them (``jobs.stages``).

One record per planned stage, in plan order. ``status`` is ``pending`` (not reached yet),
``running``, ``ok``, ``skipped`` or ``failed``; ``reason`` says why a stage was skipped or
failed (a code). The records survive a job's own retries, hand-backs and lease recovery
(so a later attempt knows which stages are done) and are cleared by an API retry.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

Status = Literal["pending", "running", "ok", "skipped", "failed"]

# Reasons a stage did not run (``skipped``) or did not finish (``failed``).
IN_RECOGNITION = "in_recognition"  # done by the recogniser itself (a whole engine)
NOT_REQUESTED = "not_requested"  # the request turned it off
NOT_NEEDED = "not_needed"  # nothing for it to do (the language is given, the text is punctuated)
UNAVAILABLE = "unavailable"  # no model can do it (preferred)
FAILED = "failed"  # it ran and failed (preferred: the job goes on with a warning)


@dataclass(frozen=True, slots=True)
class StageRecord:
    stage: str
    status: Status = "pending"
    reason: str | None = None
    model: str | None = None
    library: str | None = None
    # ``remote`` when an adapter of the stage calls a vendor (added in 0.4.0), with the
    # vendor key and the credential's region; None: local.
    location: str | None = None
    vendor: str | None = None
    region: str | None = None
    tries: int = 0
    duration_ms: int | None = None
    progress: float | None = None
    # True when a later attempt took the output from this stage's checkpoint.
    restored: bool = False
    # The stage's chained key (``runner.chain``): its checkpoint is reused only when equal.
    key: str | None = None
    # The digest of its checkpoint's bytes: what the next stage's key builds on.
    digest: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None and v is not False}

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> StageRecord | None:
        """A stored record; None for one this code cannot read (a newer field set)."""
        names = cls.__dataclass_fields__
        try:
            return cls(**{k: v for k, v in data.items() if k in names})
        except TypeError:
            return None

    def but(self, **changes: Any) -> StageRecord:
        return replace(self, **changes)


def records_of(stored: object) -> dict[str, StageRecord]:
    """The records a job row holds, by stage (unreadable entries left out)."""
    if not isinstance(stored, list):
        return {}
    found = (StageRecord.from_json(item) for item in stored if isinstance(item, Mapping))
    return {r.stage: r for r in found if r is not None}

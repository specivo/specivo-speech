"""``GET /v1/usage`` and ``GET /v1/quotas``: what a tenant used, and its limits."""

from __future__ import annotations

from datetime import datetime

from pydantic import AwareDatetime, Field, field_validator

from specivo_speech.api.v1.schemas.common import RequestModel, ResponseModel, known_values

# The longest period one usage query may cover.
USAGE_MAX_DAYS = 400
USAGE_GROUPS = ("day", "month", "kind", "model")
USAGE_KINDS = ("transcription", "conversion", "edit", "recognize")


class UsageQuery(RequestModel):
    """The period and the grouping of `GET /v1/usage`."""

    start: AwareDatetime | None = Field(
        default=None,
        alias="from",
        description="Inclusive start, RFC 3339 with an offset. Default: the start of the UTC month `to` is in.",
    )
    end: AwareDatetime | None = Field(
        default=None, alias="to", description="Exclusive end, RFC 3339 with an offset. Default: now."
    )
    group_by: str = Field(
        default="kind",
        max_length=40,
        description="Comma list of `day`, `month`, `kind`, `model` (default `kind`). With `day` or `month` each "
        "row is one UTC day or month (`day` wins when both are given).",
    )

    @field_validator("group_by")
    @classmethod
    def _groups(cls, value: str) -> str:
        names = [part.strip() for part in value.split(",") if part.strip()]
        unknown = [name for name in names if name not in USAGE_GROUPS]
        if unknown or not names:
            raise ValueError(f"Comma list of {', '.join(USAGE_GROUPS)}.")
        return ",".join(dict.fromkeys(names))

    def groups(self) -> list[str]:
        return self.group_by.split(",")


class UsageRow(ResponseModel):
    period_start: datetime | None = Field(description="The UTC day or month (grouped by `day` or `month`), else null.")
    kind: str | None = Field(
        description="What the work was (grouped by `kind`, else null). Values are added inside `/v1`; treat an "
        "unknown one as unknown.",
        json_schema_extra=known_values(USAGE_KINDS),
    )
    model_id: str | None = Field(description="The model (grouped by `model`, else null; null also for media jobs).")
    records: int = Field(description="Usage records: answered recognize calls and finished jobs.")
    audio_ms: int = Field(description="Audio processed, in milliseconds.")
    compute_ms: int = Field(description="Processing time, in milliseconds.")


class UsageList(ResponseModel):
    """The tenant's usage in `[from, to)`: one row per group, oldest period first."""

    start: datetime = Field(alias="from", serialization_alias="from")
    end: datetime = Field(alias="to", serialization_alias="to")
    group_by: list[str]
    records_from: datetime | None = Field(
        description="Usage records from before this time (the start of a UTC month) may already be deleted: "
        "sums of an earlier period may be incomplete. Null: the deployment deletes none by age. Added in 0.4.0."
    )
    data: list[UsageRow]


class QuotaLimits(ResponseModel):
    """The limits that apply to the tenant: its own quota or the deployment's default. Null: no limit."""

    max_priority: int = Field(description="The highest job priority it may ask for (0 to 9).")
    requests_per_minute: int | None = Field(description="API requests per minute, all keys together (per process).")
    max_queued_jobs: int | None = Field(description="Jobs queued at once; one more is 429 `queue_full`.")
    max_queued_audio_hours: float | None = Field(description="Audio hours queued at once (429 `queue_full`).")
    max_running_jobs: int | None = Field(description="Jobs running at once in each pool; more wait in the queue.")
    audio_hours_per_day: float | None = Field(description="Batch audio hours per UTC day (429 `quota_exceeded`).")
    audio_hours_per_month: float | None = Field(description="Batch audio hours per UTC month (429 `quota_exceeded`).")
    recognize_seconds_per_day: int | None = Field(description="Recognize audio seconds per UTC day.")
    storage_gb: float | None = Field(description="Stored files in GB of 10^9 bytes (413 `too_large` at upload).")


class QuotaUse(ResponseModel):
    """What counts against the limits now."""

    queued_jobs: int
    queued_audio_hours: float = Field(description="Probed, or estimated from the size before the probe.")
    audio_hours_today: float = Field(description="Batch audio of the UTC day: finished jobs plus open ones.")
    audio_hours_this_month: float = Field(description="Batch audio of the UTC month: finished plus open jobs.")
    recognize_seconds_today: float = Field(
        description="Recognize audio of the UTC day, calls in flight included when a quota applies."
    )
    storage_gb: float = Field(
        description="Stored files plus the expected outputs of queued and running conversions and edits, in GB."
    )


class Quotas(ResponseModel):
    limits: QuotaLimits
    used: QuotaUse

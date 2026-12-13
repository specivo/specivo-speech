"""Settings of the limits (part of ``core.settings``, which re-exports nothing of it).

- ``MediaBudgetSettings``: how long a file may take, judged by its size before it is
  probed (the media worker's time budget, the admission control's queued audio).
- ``RunningLimitSettings``: running jobs per tenant and pool (the claim; part of both).
- ``AudioQuotaSettings``: the audio quotas of the queue, the day and the month (part of both: the
  media worker checks them again with the probed duration).
- ``QuotaSettings``: the deployment's defaults of the tenant quotas (``core.quotas``),
  the deployment-wide queue ceiling and the throttle of failed key lookups.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from specivo_speech.core.settings_base import COMMON_CONFIG, SettingsBase

_COMMON = COMMON_CONFIG


class MediaBudgetSettings(SettingsBase):
    """How long a file may take, judged by its size before it is probed: the media
    worker's time budget and the queued audio the admission control counts (API)."""

    model_config = _COMMON

    media_max_duration_secs: float = Field(default=6 * 3600.0, gt=0, alias="MEDIA_MAX_DURATION_SECS")
    # The lowest bit rate a real recording has (kbit/s): bounds how much audio a file is
    # believed to hold, and so its time and its output (its size at this rate). Voice codecs
    # (Opus, AMR, GSM) have lower bounds of their own (``media.policy``).
    media_min_bitrate_kbps: int = Field(default=16, ge=1, le=1024, alias="MEDIA_MIN_BITRATE_KBPS")


def _limit(name: str, default: float = 0, *, integer: bool = False) -> Any:
    if integer:
        return Field(default=int(default), ge=0, le=1_000_000_000, alias=name)
    return Field(default=default, ge=0, le=1_000_000_000, alias=name)


class RunningLimitSettings(SettingsBase):
    """The running limit of the claim (daemon), also shown by ``GET /v1/quotas`` (API)."""

    model_config = _COMMON

    # Running jobs of one tenant in one pool at once, unless the tenant has its own
    # `max_running_jobs` quota; 0: no limit. Soft: claims at the same moment may pass it.
    tenant_max_running_jobs: int = Field(default=0, ge=0, le=100_000, alias="TENANT_MAX_RUNNING_JOBS")


class AudioQuotaSettings(SettingsBase):
    """The defaults of the audio quotas (queue, day, month) and of the storage quota: checked at submit
    (API) and again by the media worker once its probe knows the input (daemon)."""

    model_config = _COMMON

    # Audio of the queued jobs, in hours (before the probe: the header's length, or the size at
    # ADMISSION_AUDIO_KBPS).
    tenant_max_queued_audio_hours: float = _limit("TENANT_MAX_QUEUED_AUDIO_HOURS")
    # Audio of batch jobs per UTC day and month: what ran plus what is queued or running.
    tenant_audio_hours_per_day: float = _limit("TENANT_AUDIO_HOURS_PER_DAY")
    tenant_audio_hours_per_month: float = _limit("TENANT_AUDIO_HOURS_PER_MONTH")
    # Stored files of a tenant (uploads and conversion and edit outputs; not the internal
    # recognition copies), checked at upload and before a conversion or edit.
    tenant_storage_gb: float = _limit("TENANT_STORAGE_GB")


class QuotaSettings(RunningLimitSettings, AudioQuotaSettings):
    """The deployment's defaults of the tenant quotas (``core.quotas``): a tenant's own
    value (``tenants set NAME --quota``) wins, 0 is no limit. Also the deployment-wide
    queue ceiling and the throttle of failed key lookups. Added in 0.3.0."""

    model_config = _COMMON

    # Requests per minute of one tenant (all its keys together), per API process.
    tenant_requests_per_minute: int = _limit("TENANT_REQUESTS_PER_MINUTE", integer=True)
    # Admission at submit: the tenant's queued jobs.
    tenant_max_queued_jobs: int = _limit("TENANT_MAX_QUEUED_JOBS", 1000, integer=True)
    # Audio of POST /v1/recognize per UTC day (the realtime worker).
    tenant_recognize_seconds_per_day: int = _limit("TENANT_RECOGNIZE_SECONDS_PER_DAY", integer=True)
    # The bit rate an unprobed input counts at for the audio quotas, until the media
    # worker's probe replaces the estimate with the real duration (a typical compressed
    # rate: a file of lower bit rate counts less than it holds, never refused for more).
    admission_audio_kbps: int = Field(default=128, ge=8, le=10_000, alias="ADMISSION_AUDIO_KBPS")
    # Queued audio of every tenant together in one pool; a job that would pass it is refused.
    pool_max_queued_hours: float = _limit("POOL_MAX_QUEUED_HOURS")
    # Retry-After of 429 `queue_full`.
    queue_full_retry_after_secs: int = Field(default=60, ge=1, le=3600, alias="QUEUE_FULL_RETRY_AFTER_SECS")
    # Failed key lookups per client address (per process): a burst, then this many per
    # minute; beyond it 429 `rate_limited` before the database is asked. 0 turns it off.
    auth_failures_per_minute: int = Field(default=30, ge=0, le=100_000, alias="AUTH_FAILURES_PER_MINUTE")
    auth_failure_burst: int = Field(default=10, ge=1, le=100_000, alias="AUTH_FAILURE_BURST")


class TranscriptSizeSettings(SettingsBase):
    """The largest transcript (its JSON size) that is parsed: by the API for a view or an
    export (a larger one answers 413 `too_large`; the whole JSON document is still served,
    streamed), by the media worker for an edit's `retime_transcript_id` (added in 0.4.0)."""

    model_config = _COMMON

    transcript_render_max_mb: int = Field(default=64, ge=1, le=512, alias="TRANSCRIPT_RENDER_MAX_MB")

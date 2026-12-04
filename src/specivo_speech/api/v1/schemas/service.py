"""Models and the operator's deployment status."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import Field

from specivo_speech.api.v1.schemas.common import ResponseModel, open_string

KINDS = ("recognizer", "aligner", "diarizer", "vad", "language_id", "punctuator")


class ModelLicence(ResponseModel):
    code: str | None = Field(description="SPDX id of the model's code licence, when known.")
    weights: str | None = Field(description="SPDX id of the weights' licence, when known.")
    attribution: str | None = Field(description="The text a deployment shows when it uses the model.")
    use: str = open_string(
        ("commercial", "non_commercial", "unknown"),
        "The class of the weights' licence: `commercial` (allows commercial use), `non_commercial` (it does not) "
        "or `unknown` (no licence stated, or one not classified). `models install` installs `non_commercial` and "
        "`unknown` models only with an explicit licence acceptance.",
    )
    terms_url: str | None


class ModelDevice(ResponseModel):
    device: str = open_string(("cuda", "cpu", "mps"), "Where it runs.")
    compute_types: list[str]
    memory_mb: int = Field(description="Memory it needs there; an estimate unless `measured`.")
    rtf: float | None = Field(description="Processing time over audio time; an estimate unless `measured`.")
    measured: bool


class ModelResource(ResponseModel):
    """A catalogue entry that a running worker has installed."""

    id: str = Field(description="Pin it in `models.<stage>`. Ids carry the model's version; there are no aliases.")
    label: str
    kind: str = open_string(KINDS, "The stage it serves.")
    adapter: str
    location: str = open_string(("local", "remote"), "Where inference runs.")
    tier: str = open_string(("fast", "balanced", "accurate"), "Quality tier inside its kind.")
    languages: list[str] = Field(description="The language codes it covers (listed, never a wildcard).")
    capabilities: dict[str, Any] = Field(
        description="By kind. Recognizer: `word_timings` (`native`, `none`), `punctuation`, `raw_text`, "
        "`language_detection`, `max_chunk_ms`, `recognize`, `streaming`, ...; aligner: `word_unit`; diarizer: "
        "`max_speakers`, `overlap`."
    )
    pools: list[str] = Field(description="The pools whose running workers all have it installed.")
    devices: list[ModelDevice]
    licence: ModelLicence
    gated: bool = Field(description="Its terms had to be accepted on the model hub to install it.")
    status: str = open_string(("stable", "experimental", "deprecated"), "Its catalogue status.")
    size_bytes: int = Field(description="The size of its pinned files (0: shipped inside a package).")


class ModelList(ResponseModel):
    """The models that running workers have installed (catalogue entries)."""

    data: list[ModelResource]


class PoolInfo(ResponseModel):
    name: str
    available: str = open_string(("now", "on_demand"), "`now`: a worker of the pool is running.")
    workers: int


class LanguageCoverage(ResponseModel):
    """Which stages have a model for one language (the coverage table)."""

    code: str
    recognizers: list[str] = Field(description="Recognisers that list the language.")
    aligners: list[str] = Field(description="Aligners for it (word timings for recognisers without their own).")
    language_id: bool = Field(description="An installed recogniser detects the language (`language: auto`).")
    punctuators: list[str]


class Features(ResponseModel):
    diarization: bool = Field(description="A speaker separation model is installed.")
    word_timings: bool = Field(description="Some recogniser or aligner gives word timings.")
    url_fetch: bool
    remote_engines: bool
    streaming: bool


class Limits(ResponseModel):
    max_upload_bytes: int


class Capabilities(ResponseModel):
    """What this deployment can run now: the models every running inference worker has
    installed (any of them may take a job). The planner routes only to these models."""

    transcript_format_versions: list[int]
    pools: list[PoolInfo]
    models: list[ModelResource]
    languages: list[LanguageCoverage]
    tiers: list[str] = Field(description="The recogniser tiers installed (a request's `tier` picks among them).")
    features: Features
    limits: Limits


class GpuInfo(ResponseModel):
    available: bool
    info: str | None = None


class DiskUsage(ResponseModel):
    total_gb: float
    used_gb: float
    free_gb: float
    percent: float


class JobStatusCount(ResponseModel):
    queued: int = 0
    running: int = 0
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0


class WorkerStatus(ResponseModel):
    id: uuid.UUID
    kind: str
    pool: str | None
    state: str
    models: list[str] = Field(description="Loaded now.")
    installed: list[str] = Field(description="Catalogue ids it can load (installed in its models directory).")
    current_job_id: uuid.UUID | None
    started_at: datetime
    heartbeat_at: datetime


class AdminStatus(ResponseModel):
    """The deployment: live workers, job counts of every tenant, GPU and disk. This shape is
    not final before the first release."""

    workers: list[WorkerStatus]
    jobs: JobStatusCount
    gpu_info: GpuInfo
    disk_usage: DiskUsage | None

"""Capabilities and models."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from specivo_speech.api.v1.schemas.common import ResponseModel, open_string
from specivo_speech.api.v1.schemas.output_formats import FormatInfo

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
    memory_mb: int = Field(
        description="Memory the loaded model holds there (weights and runtime); an estimate unless `measured`."
    )
    decode_mb: int | None = Field(
        default=None,
        description="Working memory a running job needs on top of `memory_mb`, for a recording of up to "
        "about 20 minutes (a Whisper model: a batch of 16 chunks; GigaAM: a batch of 4); null when not stated. "
        "An estimate unless `measured`.",
    )
    rtf: float | None = Field(description="Processing time over audio time; an estimate unless `measured`.")
    measured: bool = Field(
        description="The figures were measured on this model on this device. False for figures copied from "
        "another model of the same class (`measured_as`) and for estimates."
    )
    measured_as: str | None = Field(
        default=None,
        description="The id of the model of the same architecture and size whose measurement on this device "
        "the figures copy (applied by class, not measured on this model); null when the figures are this "
        "model's own measurement or an estimate. Added in 0.3.0.",
    )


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
    pools: list[str] = Field(
        description="The inference pools that can run it: every running worker of the pool has it installed, or "
        "the last worker of a pool that is started on demand had it."
    )
    devices: list[ModelDevice]
    licence: ModelLicence
    gated: bool = Field(description="Its terms had to be accepted on the model hub to install it.")
    status: str = open_string(("stable", "experimental", "deprecated"), "Its catalogue status.")
    size_bytes: int = Field(description="The size of its pinned files (0: shipped inside a package).")


class ModelList(ResponseModel):
    """The models that running workers have installed (catalogue entries), and those of the pools
    that are started on demand."""

    data: list[ModelResource]


class PoolInfo(ResponseModel):
    name: str
    available: str = open_string(
        ("now", "on_demand"),
        "`now`: a worker of the pool is running. `on_demand` (sent since 0.4.0): none is, and a job for the pool "
        "waits until one starts.",
    )
    workers: int = Field(description="The pool's running workers.")


class LanguageCoverage(ResponseModel):
    """Which stages have a model for one language (the coverage table)."""

    code: str
    recognizers: list[str] = Field(description="Recognisers that list the language.")
    aligners: list[str] = Field(description="Aligners for it (word timings for recognisers without their own).")
    language_id: bool = Field(
        description="An installed recogniser detects the language (`language: auto`, `language_candidates`, "
        "`code_switching: segments`)."
    )
    punctuators: list[str]
    word_unit: str | None = Field(
        default=None,
        description="What a timed word is for the language: the first aligner's unit (`word`, `character`), "
        "or `word` with a recogniser that times words itself; null without word timings. Added in 0.2.0.",
        json_schema_extra={"x-known-values": ["word", "character"]},
    )


class Features(ResponseModel):
    diarization: bool = Field(description="A speaker separation model is installed.")
    language_detection: bool = Field(
        default=False,
        description="A recogniser that detects the language is installed (`language: auto`, `language_candidates`, "
        "`code_switching: segments`). Added in 0.2.0.",
    )
    word_timings: bool = Field(description="Some recogniser or aligner gives word timings.")
    url_fetch: bool
    remote_engines: bool
    streaming: bool


class Limits(ResponseModel):
    max_upload_bytes: int


class PresetInfo(ResponseModel):
    """Whether the media workers can write one conversion preset (added in 0.3.0)."""

    name: str = open_string(
        ("playback", "playback-aac", "recognition", "archive"), "The preset (`preset` of a conversion or edit)."
    )
    status: str = open_string(
        ("available", "unavailable", "unknown"),
        "`available`: every running media worker that checked its ffmpeg can write the preset: it has the encoder "
        "and the container format (for `playback`, WebM). "
        "`unavailable`: one of them lacks it; a conversion or edit that writes the preset is refused with "
        "`preset_unavailable`. `unknown`: no running media worker has checked yet; a job waits for one.",
    )


class Capabilities(ResponseModel):
    """What this deployment can run now: for each inference pool, the models every running worker of
    the pool has installed (any of them may take its jobs). The planner routes only to these models,
    and runs all stages of a job in one pool (`models[].pools`)."""

    transcript_format_versions: list[int]
    pools: list[PoolInfo]
    models: list[ModelResource]
    languages: list[LanguageCoverage]
    tiers: list[str] = Field(description="The recogniser tiers installed (a request's `tier` picks among them).")
    features: Features
    limits: Limits
    conversion_presets: list[PresetInfo] = Field(
        default_factory=list,
        description="The conversion presets and whether the media workers' ffmpeg can write each. Added in 0.3.0.",
    )
    conversion_formats: list[FormatInfo] = Field(
        default_factory=list,
        description="The custom output formats (`format` of a conversion or an edit's output): what each takes, and "
        "whether the media workers can write it. Added in 0.4.0.",
    )

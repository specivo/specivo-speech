"""Code-defined registry of transcription models and diarization methods.

Single source of truth shared by the API (listing + validation) and the daemon
(engine selection). Pure Python — never import heavy ML libs at module load.
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass

DIARIZATION_METHODS: tuple[str, ...] = ("pyannote", "none")
DEFAULT_MODEL_ID: str = "whisper-large-v3"


# Capability flags, returned by GET /v1/models so clients choose by ability
# and deployments by cost. Speaker separation is the `diarization` tuple.
CAPABILITY_FLAGS: tuple[str, ...] = (
    "word_timestamps",  # words carry start/end times
    "punctuation",  # produces punctuated text
    "raw_text",  # also produces plain lower-case text (segment text_raw)
    "longform",  # handles long files natively
    "streaming",  # the service can run it incrementally (no endpoint yet)
    "cpu_feasible",  # reasonable without a GPU
    "recognize",  # allowed as a pinned model for synchronous recognize
)


@dataclass(frozen=True)
class ModelSpec:
    id: str  # always carries the model version; no aliases
    engine: str  # "whisperx" | "gigaam"
    label: str
    languages: tuple[str, ...]  # ("multi",) or a concrete list like ("ru",)
    default_language: str | None  # auto-set when picked; None -> "auto"
    diarization: tuple[str, ...]  # subset of DIARIZATION_METHODS
    weights: str | None = None  # HF path / engine model name (gigaam: "v4_ctc")
    whisper_size: str | None = None  # faster-whisper size for whisperx entries
    word_timestamps: bool = True
    punctuation: bool = True
    raw_text: bool = False
    longform: bool = True
    streaming: bool = False
    cpu_feasible: bool = False
    recognize: bool = False

    def capabilities(self) -> dict[str, bool]:
        return {flag: getattr(self, flag) for flag in CAPABILITY_FLAGS}


REGISTRY: tuple[ModelSpec, ...] = (
    ModelSpec(
        "whisper-large-v3",
        "whisperx",
        "Whisper large-v3 (multilingual)",
        ("multi",),
        None,
        ("pyannote", "none"),
        whisper_size="large-v3",
    ),
    ModelSpec(
        "whisper-turbo",
        "whisperx",
        "Whisper large-v3-turbo (multilingual)",
        ("multi",),
        None,
        ("pyannote", "none"),
        whisper_size="large-v3-turbo",
    ),
    ModelSpec(
        "whisper-medium",
        "whisperx",
        "Whisper medium (multilingual)",
        ("multi",),
        None,
        ("pyannote", "none"),
        whisper_size="medium",
    ),
    ModelSpec(
        "whisper-small",
        "whisperx",
        "Whisper small (multilingual)",
        ("multi",),
        None,
        ("pyannote", "none"),
        whisper_size="small",
        cpu_feasible=True,
    ),
    ModelSpec(
        "whisper-base",
        "whisperx",
        "Whisper base (multilingual)",
        ("multi",),
        None,
        ("pyannote", "none"),
        whisper_size="base",
        cpu_feasible=True,
    ),
    ModelSpec(
        "whisper-th-large-v3",
        "whisperx",
        "Whisper Thai large-v3 (biodatlab)",
        ("th",),
        "th",
        ("pyannote", "none"),
        weights="biodatlab/whisper-th-large-v3-combined",
    ),
    # GigaAM v4 CTC (Sber, salute-developers/GigaAM 1.0.0). Streaming exists in
    # the package but the service has no streaming endpoint yet, so it is off.
    ModelSpec(
        "gigaam-v4-ctc",
        "gigaam",
        "GigaAM v4 CTC (Russian)",
        ("ru",),
        "ru",
        ("pyannote", "none"),
        weights="v4_ctc",
        raw_text=True,
        cpu_feasible=True,
        recognize=True,
    ),
)

_BY_ID: dict[str, ModelSpec] = {s.id: s for s in REGISTRY}

# quality preset -> registry id (backward compat with the old `quality` field)
QUALITY_ALIAS: dict[str, str] = {
    "best": "whisper-large-v3",
    "turbo": "whisper-turbo",
    "medium": "whisper-medium",
    "small": "whisper-small",
    "base": "whisper-base",
}


class ComboError(ValueError):
    """Raised when a (model, language, diarize_method) combination is invalid."""


def all_models() -> tuple[ModelSpec, ...]:
    return REGISTRY


def get(model_id: str) -> ModelSpec | None:
    return _BY_ID.get(model_id)


def is_available(spec: ModelSpec) -> bool:
    """True unless the spec needs an optional engine package that is missing."""
    if spec.engine == "gigaam":
        return importlib.util.find_spec("gigaam") is not None
    return True


def engine_installed(spec: ModelSpec) -> bool:
    """The library of the spec's engine is importable here."""
    module = {"gigaam": "gigaam", "whisperx": "faster_whisper"}.get(spec.engine)
    return module is None or importlib.util.find_spec(module) is not None


def enabled_models(enabled_ids: list[str] | None) -> list[ModelSpec]:
    """Return available models, optionally filtered to an enabled-id allowlist.

    enabled_ids None or empty -> all registered+available models.
    """
    if enabled_ids:
        specs = [s for s in REGISTRY if s.id in set(enabled_ids)]
    else:
        specs = list(REGISTRY)
    return [s for s in specs if is_available(s)]


def quality_to_model_id(quality: str | None) -> str | None:
    if not quality:
        return None
    return QUALITY_ALIAS.get(quality)


def resolve_model_id(model: str | None, quality: str | None, default_model: str | None) -> str:
    """The model a job runs: the requested model, else the quality alias, else the default."""
    if model:
        return model
    return quality_to_model_id(quality) or default_model or DEFAULT_MODEL_ID


def resolve_language(spec: ModelSpec, requested: str | None) -> str:
    """Return the effective language, enforcing the model's constraint."""
    if spec.languages == ("multi",):
        return requested if requested else "auto"
    allowed = spec.languages[0]
    if requested in (None, "", "auto", allowed):
        return allowed
    raise ComboError(f"model '{spec.id}' only supports language '{allowed}', got '{requested}'")


def whisper_model_name(spec: ModelSpec) -> str:
    name = spec.weights or spec.whisper_size
    if name is None:
        raise ComboError(f"model '{spec.id}' has no whisper weights/size")
    return name


def validate_combo(model_id: str, language: str | None, diarize_method: str | None) -> ModelSpec:
    spec = get(model_id)
    if spec is None:
        raise ComboError(f"unknown model '{model_id}'")
    resolve_language(spec, language)  # raises on conflict
    if diarize_method is not None and diarize_method not in spec.diarization:
        raise ComboError(f"model '{model_id}' does not support diarization '{diarize_method}'")
    return spec

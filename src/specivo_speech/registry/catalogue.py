"""The model catalogue: every model the service knows, as data.

The built-in catalogue is the YAML files in ``registry/models/`` (one per model family),
shipped with the package. A deployment overlay (``MODELS_OVERLAY_DIR``, a directory of
``*.yaml`` files) adds models (a fine-tune) or changes fields of built-in ones (measured
memory, another tier). It is read only when nobody but the operator can change it
(``core.operator_only``). Each file holds ``models:``, a list of entries; other top-level
keys must start with ``x-`` (anchors for shared values, such as a language list).

An entry names what a model is (``kind``: which stage it serves), which adapter runs it,
what it covers (``languages``, ``tier``, ``capabilities``), what it needs (``devices``
with memory) and where its weights come from (``artifacts``: a hub repository pinned to
a commit, or URLs, each file with its size and sha256). Ids carry the model's version
and are never re-pointed: new weights mean a new id. There are no aliases.

What is installed in the models directory is ``registry.installed``; what is downloaded
and checked is ``registry.install``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from specivo_speech.core import operator_only
from specivo_speech.core.error_text import OwnMessage
from specivo_speech.core.models_dir import CACHE_SUBDIRS
from specivo_speech.core.remote_policy import Endpoint, endpoints_of
from specivo_speech.core.settings import ConfigurationError

Kind = Literal["recognizer", "aligner", "diarizer", "vad", "language_id", "punctuator"]
Tier = Literal["fast", "balanced", "accurate"]
TIERS: tuple[Tier, ...] = ("fast", "balanced", "accurate")
DeviceName = Literal["cuda", "cpu", "mps"]

ID_PATTERN = r"^[a-z0-9][a-z0-9.-]{1,79}$"
# Names under MODELS_DIR that are not models (the libraries' caches).
RESERVED_IDS = frozenset(CACHE_SUBDIRS)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_REVISION = re.compile(r"^[0-9a-f]{40}$")

# The capability fields each kind may declare (see the models and routing design page).
CAPABILITY_FIELDS: dict[str, frozenset[str]] = {
    "recognizer": frozenset(
        {
            "word_timings",  # native or none
            "punctuation",
            "raw_text",
            "language_detection",
            "max_chunk_ms",
            "accepts_whole_file",
            "max_file_ms",
            "batching",
            "recognize",  # allowed on the synchronous path (the realtime worker)
            "streaming",  # none, utterance, incremental
            "hints",
        }
    ),
    "aligner": frozenset({"word_unit"}),
    "diarizer": frozenset({"max_speakers", "overlap"}),
    "language_id": frozenset({"min_audio_ms"}),
    "vad": frozenset(),
    "punctuator": frozenset(),
}


# The shortest chunk window a recogniser may ask for (``pipeline.chunking.ChunkPolicy``).
MIN_CHUNK_MS = 1000


def _check_window(window: Any) -> None:
    """``max_chunk_ms``, when given: whole milliseconds, at least ``MIN_CHUNK_MS`` (a job
    would fail at its chunk planner otherwise, long after the catalogue loaded)."""
    if window is None:
        return
    if isinstance(window, bool) or not isinstance(window, int) or window < MIN_CHUNK_MS:
        raise ValueError(f"capabilities.max_chunk_ms is whole milliseconds, at least {MIN_CHUNK_MS}")


class CatalogueError(ConfigurationError):
    """A catalogue or overlay file is not valid (the message names the file and field)."""


class UnknownModel(OwnMessage, ValueError):
    """A model id the catalogue does not have, or of another kind than asked (a job's
    plan names it: the API's and the worker's catalogues differ). Not retried."""


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Device(_Frozen):
    """Where the model runs and what it needs there. ``memory_mb`` is the memory the
    loaded model holds (weights and runtime, resident). ``decode_mb`` is the working
    memory a running job needs on top of it (None: not stated, counts as 0); the model
    pool reserves it for the running job's models only. ``memory_mb``, ``decode_mb`` and
    ``rtf`` (processing time over audio time) are estimates unless ``measured`` (this
    model was measured on this device) or ``measured_as`` (the id of another model of the
    same architecture and size whose measurement on this device the figures copy: applied
    by class, not measured on this model). An entry sets at most one of the two."""

    device: DeviceName
    compute_types: tuple[str, ...]
    memory_mb: int = Field(ge=1)
    decode_mb: int | None = Field(default=None, ge=0)
    rtf: float | None = Field(default=None, gt=0)
    measured: bool = False
    measured_as: str | None = Field(default=None, pattern=ID_PATTERN)

    @model_validator(mode="after")
    def _one_source(self) -> Device:
        if self.measured and self.measured_as is not None:
            raise ValueError("set measured (this model was measured) or measured_as (another one was), not both")
        return self


class ArtifactFile(_Frozen):
    """One file of an artifact: its path inside the model's directory (and inside the hub
    repository), its size and sha256; ``url`` for a ``url`` artifact."""

    path: str
    size: int = Field(ge=0)
    sha256: str
    url: str | None = None

    @field_validator("path")
    @classmethod
    def _relative(cls, v: str) -> str:
        parts = v.split("/")
        if not v or v.startswith("/") or any(p in ("", ".", "..") for p in parts) or "\\" in v:
            raise ValueError("a relative path without '.', '..' or empty parts")
        return v

    @field_validator("sha256")
    @classmethod
    def _hex(cls, v: str) -> str:
        if not _SHA256.match(v):
            raise ValueError("64 lower-case hex digits")
        return v

    @field_validator("url")
    @classmethod
    def _https(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith("https://"):
            raise ValueError("an https URL")
        return v


class Conversion(_Frozen):
    """The install step converts the downloaded files (a Transformers checkpoint) into
    CTranslate2's format, quantized for the device it is installed for."""

    to: Literal["ctranslate2"]
    quantization: dict[DeviceName, str]
    copy_files: tuple[str, ...] = ()


class Artifact(_Frozen):
    """Where weights come from. ``huggingface``: ``repo`` at commit ``revision``.
    ``url``: every file names its URL. ``package``: files shipped inside an installed
    Python package (``package`` is its import name), checked, never downloaded."""

    source: Literal["huggingface", "url", "package"]
    repo: str | None = None
    revision: str | None = None
    package: str | None = None
    files: tuple[ArtifactFile, ...]
    convert: Conversion | None = None

    @model_validator(mode="after")
    def _complete(self) -> Artifact:
        if not self.files:
            raise ValueError("an artifact lists its files")
        if self.source == "huggingface" and (not self.repo or not _REVISION.match(self.revision or "")):
            raise ValueError("a huggingface artifact names its repo and a 40-digit commit revision")
        if self.source == "url" and any(f.url is None for f in self.files):
            raise ValueError("every file of a url artifact names its url")
        if self.source == "package" and not self.package:
            raise ValueError("a package artifact names the package")
        return self


LicenceUse = Literal["commercial", "non_commercial", "unknown"]
# The classes ``models install`` installs only with ``--accept-licence <id>``.
OPT_IN_USES: frozenset[str] = frozenset({"non_commercial", "unknown"})

# SPDX ids of weights licences that allow commercial use. Any other id is ``unknown``
# unless it is a Creative Commons NonCommercial licence (``-NC`` in the id).
COMMERCIAL_LICENCES = frozenset(
    {
        "Apache-2.0",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "CC-BY-3.0",
        "CC-BY-4.0",
        "CC-BY-SA-3.0",
        "CC-BY-SA-4.0",
        "CC0-1.0",
        "ISC",
        "MIT",
        "MPL-2.0",
        "Unlicense",
    }
)
_COMMERCIAL_FOLDED = frozenset(i.casefold() for i in COMMERCIAL_LICENCES)
_NON_COMMERCIAL = re.compile(r"^CC-BY-NC(-|$)", re.IGNORECASE)


def licence_use(weights: str | None) -> LicenceUse:
    """The use class of a weights licence id: ``commercial`` for a known permissive or
    attribution licence, ``non_commercial`` for a Creative Commons NC licence, else
    (no id, or an id this table does not know) ``unknown``."""
    spdx = (weights or "").strip()  # SPDX ids are case-insensitive
    if not spdx:
        return "unknown"
    if _NON_COMMERCIAL.match(spdx):
        return "non_commercial"
    return "commercial" if spdx.casefold() in _COMMERCIAL_FOLDED else "unknown"


class Licence(_Frozen):
    """SPDX ids where they exist. ``attribution`` is the text a deployment must show.

    ``use`` is the class of the weights' licence: ``commercial``, ``non_commercial`` or
    ``unknown``. Left out, it is derived from ``weights`` (``licence_use``). The shipped
    entries leave it out; a deployment overlay sets it where the id alone does not tell
    (a licence bought separately, a custom licence read by a person). ``models install`` refuses ``non_commercial`` and
    ``unknown`` models unless the operator accepts the licence for that model.
    """

    code: str | None = None
    weights: str | None = None
    attribution: str | None = None
    use: LicenceUse = "unknown"
    terms_url: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _derive_use(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and data.get("use") is None:
            weights = data.get("weights")
            return {**data, "use": licence_use(weights if isinstance(weights, str) else None)}
        return data

    @property
    def needs_opt_in(self) -> bool:
        """``models install`` installs it only with ``--accept-licence <id>``."""
        return self.use in OPT_IN_USES

    def describe(self) -> str:
        """For messages: the weights' licence id (or that none is stated) and its class."""
        return f"{self.weights or 'licence not stated'}, {self.use.replace('_', '-')} use"

    def refusal(self) -> str:
        """Why ``models install`` wants an opt-in for it (``needs_opt_in``)."""
        if self.use == "non_commercial":
            return f"its weights' licence, {self.weights}, does not allow commercial use"
        if not self.weights:
            return "its weights' licence is not stated"
        return f"its weights' licence, {self.weights}, is not one this catalogue classifies"


class ModelEntry(_Frozen):
    """One model of the catalogue (see the models and routing design page)."""

    id: str = Field(pattern=ID_PATTERN)
    label: str
    kind: Kind
    adapter: str
    location: Literal["local", "remote"] = "local"
    vendor: str | None = None
    languages: tuple[str, ...] = ()
    tier: Tier = "balanced"
    capabilities: dict[str, Any] = Field(default_factory=dict)
    devices: tuple[Device, ...] = ()
    pool: str | None = None
    artifacts: tuple[Artifact, ...] = ()
    licence: Licence = Field(default_factory=Licence)
    gated: bool = False
    status: Literal["stable", "experimental", "deprecated"] = "stable"
    # Adapter-specific settings (a torchaudio bundle name, a checkpoint name).
    options: dict[str, Any] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def _not_reserved(cls, v: str) -> str:
        if v in RESERVED_IDS:
            raise ValueError(f"'{v}' is a directory of MODELS_DIR's caches, not a model id")
        return v

    @model_validator(mode="after")
    def _consistent(self) -> ModelEntry:
        unknown = set(self.capabilities) - CAPABILITY_FIELDS[self.kind]
        if unknown:
            raise ValueError(f"capabilities a {self.kind} does not have: {', '.join(sorted(unknown))}")
        _check_window(self.capabilities.get("max_chunk_ms"))
        if self.location == "remote":
            _check_remote(self)
        elif not self.devices:
            raise ValueError("at least one device")
        if self.kind in ("recognizer", "aligner") and not self.languages:
            raise ValueError(f"a {self.kind} lists its languages")
        if "*" in self.languages:
            raise ValueError("list the languages; '*' is not allowed (routing never guesses)")
        if self.licence.needs_opt_in and self.artifacts and all(a.source == "package" for a in self.artifacts):
            # Shipped inside a Python package: there is no install that could record the
            # acceptance, so it would run unaccepted.
            raise ValueError(
                f"a model shipped inside a package cannot have a licence that needs an opt-in ({self.licence.use})"
            )
        return self

    # -- what routing asks -----------------------------------------------------

    def covers(self, language: str) -> bool:
        """The model lists ``language`` (or its primary subtag: ``pt-BR`` -> ``pt``)."""
        return language in self.languages or primary(language) in self.languages

    def capability(self, name: str, default: Any = None) -> Any:
        return self.capabilities.get(name, default)

    @property
    def detects_language(self) -> bool:
        return bool(self.capability("language_detection", False))

    @property
    def native_word_timings(self) -> bool:
        return self.capability("word_timings", "none") == "native"

    def device(self, name: str) -> Device | None:
        return next((d for d in self.devices if d.device == name), None)

    def cost(self) -> int:
        """The least memory it needs on any device (the planner's last tie-break); 0 for a
        remote model, which holds no memory here."""
        return min((d.memory_mb for d in self.devices), default=0)

    def size(self) -> int:
        """Bytes to download (the pinned files of every artifact)."""
        return sum(f.size for a in self.artifacts for f in a.files)


_VENDOR = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
# Adapters of remote models are named ``remote-...`` (``engines.remote.ADAPTERS``).
REMOTE_ADAPTER_PREFIX = "remote-"


def _check_remote(entry: ModelEntry) -> None:
    """A remote model (``location: remote``) names its vendor (the key the tenant and
    request policies use), runs on a ``remote-...`` adapter, a recogniser only, has no
    weights to install and no device here, and lists its endpoints well-formed."""
    if entry.vendor is None or not _VENDOR.match(entry.vendor):
        raise ValueError("a remote model names its vendor: lower-case letters, digits and '-' (1 to 40)")
    if not entry.adapter.startswith(REMOTE_ADAPTER_PREFIX):
        raise ValueError(f"a remote model runs on a '{REMOTE_ADAPTER_PREFIX}...' adapter")
    if entry.kind != "recognizer":
        raise ValueError("only recognisers can be remote")
    if entry.artifacts or entry.devices or entry.gated:
        raise ValueError("a remote model has no artifacts, devices or gating here")
    endpoints_of(entry.options)  # the vendor's endpoints and regions, the operator's list


def vendor_endpoints(entries: Iterable[ModelEntry], vendor: str) -> tuple[Endpoint, ...]:
    """Every endpoint the remote entries of ``vendor`` list (the operator's), in order."""
    found: dict[str, Endpoint] = {}
    for entry in entries:
        if entry.location == "remote" and entry.vendor == vendor:
            for endpoint in endpoints_of(entry.options):
                found.setdefault(endpoint.url, endpoint)
    return tuple(found.values())


def primary(language: str) -> str:
    return language.split("-", 1)[0].lower()


@dataclass(frozen=True)
class Catalogue:
    """The entries by id, in the order the files list them."""

    entries: Mapping[str, ModelEntry] = field(default_factory=dict)

    def __iter__(self) -> Iterator[ModelEntry]:
        return iter(self.entries.values())

    def __len__(self) -> int:
        return len(self.entries)

    def __contains__(self, model_id: object) -> bool:
        return model_id in self.entries

    def get(self, model_id: str) -> ModelEntry | None:
        return self.entries.get(model_id)

    def require(self, model_id: str) -> ModelEntry:
        entry = self.entries.get(model_id)
        if entry is None:
            raise UnknownModel(f"model '{model_id}' is not in the catalogue")
        return entry

    def of_kind(self, kind: str) -> list[ModelEntry]:
        return [e for e in self.entries.values() if e.kind == kind]

    def subset(self, ids: Iterable[str]) -> Catalogue:
        wanted = set(ids)
        return Catalogue({k: v for k, v in self.entries.items() if k in wanted})


# -- loading -------------------------------------------------------------------

BUILTIN_PACKAGE = "specivo_speech.registry"
BUILTIN_DIR = "models"
# Fields of an overlay entry merged into the built-in one (others replace it whole).
_MERGED = ("capabilities", "licence", "options")


def _documents(name: str, text: str) -> list[dict[str, Any]]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CatalogueError(f"{name}: not valid YAML: {exc}") from exc
    if data is None:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise CatalogueError(f"{name}: a mapping with a 'models' list")
    extra = [k for k in data if k != "models" and not str(k).startswith("x-")]
    if extra:
        raise CatalogueError(f"{name}: unknown top-level keys {extra} (only 'models' and 'x-...' anchors)")
    items = data["models"]
    if not all(isinstance(item, dict) for item in items):
        raise CatalogueError(f"{name}: every item of 'models' is a mapping")
    return items


def _entry(name: str, raw: Mapping[str, Any]) -> ModelEntry:
    try:
        return ModelEntry.model_validate(dict(raw))
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or '(entry)'}: {e['msg']}" for e in exc.errors())
        raise CatalogueError(f"{name}: model '{raw.get('id', '?')}': {problems}") from None


def _builtin_files() -> list[tuple[str, str]]:
    root = resources.files(BUILTIN_PACKAGE) / BUILTIN_DIR
    files = sorted((p for p in root.iterdir() if p.name.endswith(".yaml")), key=lambda p: p.name)
    return [(f"catalogue {p.name}", p.read_text(encoding="utf-8")) for p in files]


def _overlay_files(overlay_dir: Path) -> list[tuple[str, str]]:
    if not overlay_dir.is_dir():
        raise CatalogueError(f"MODELS_OVERLAY_DIR {overlay_dir} is not a directory")
    # Its entries choose the weights that are loaded: only the operator may change it.
    overlay_dir = operator_only.check(overlay_dir, "MODELS_OVERLAY_DIR", CatalogueError)
    paths = sorted(p for p in overlay_dir.iterdir() if p.suffix in (".yaml", ".yml") and p.is_file())
    return [(str(p), p.read_text(encoding="utf-8")) for p in paths]


def _merge(base: ModelEntry, override: Mapping[str, Any]) -> dict[str, Any]:
    merged = base.model_dump(mode="json")
    for key, value in override.items():
        if key in _MERGED and isinstance(value, Mapping):
            merged[key] = {**merged.get(key, {}), **value}
        else:
            merged[key] = value
    _rederive_use(merged, override.get("licence"))
    return merged


def _rederive_use(merged: dict[str, Any], licence: Any) -> None:
    """An overlay that changes the weights' licence id without naming ``use`` gets the
    class of the new id, not the built-in entry's class of the old one."""
    if isinstance(licence, Mapping) and "weights" in licence and "use" not in licence:
        merged["licence"].pop("use", None)


def _add_builtin(entries: dict[str, ModelEntry], name: str, text: str) -> None:
    for raw in _documents(name, text):
        entry = _entry(name, raw)
        if entry.id in entries:
            raise CatalogueError(f"{name}: model '{entry.id}' is listed twice")
        entries[entry.id] = entry


def _apply_overlay(
    entries: dict[str, ModelEntry], added: set[str], name: str, text: str, touched: set[str] | None = None
) -> None:
    """An overlay item changes the built-in entry of its id, or adds a model."""
    for raw in _documents(name, text):
        model_id = str(raw.get("id"))
        if touched is not None:
            touched.add(model_id)
        if model_id in added:
            raise CatalogueError(f"{name}: model '{model_id}' is added twice by the overlay")
        base = entries.get(model_id)
        if base is None:
            added.add(model_id)
            entries[model_id] = _entry(name, raw)
        else:
            entries[model_id] = _entry(name, _merge(base, raw))


def build(builtin: Sequence[tuple[str, str]], overlay: Sequence[tuple[str, str]] = ()) -> Catalogue:
    """The catalogue of ``builtin`` files and ``overlay`` files, each ``(name, text)``."""
    entries: dict[str, ModelEntry] = {}
    for name, text in builtin:
        _add_builtin(entries, name, text)
    _check_measured_as(entries, set(entries))  # the shipped files are consistent
    added: set[str] = set()
    touched: set[str] = set()
    for name, text in overlay:
        _apply_overlay(entries, added, name, text, touched)
    _check_measured_as(entries, touched)
    return Catalogue(entries)


def _measured_source(entries: Mapping[str, ModelEntry], entry: ModelEntry, device: Device) -> bool:
    """``device.measured_as`` names another entry measured on the same device."""
    other = entries.get(device.measured_as or "")
    measured = other.device(device.device) if other is not None and other.id != entry.id else None
    return measured is not None and measured.measured


def _check_measured_as(entries: dict[str, ModelEntry], strict: set[str]) -> None:
    """Every ``measured_as`` names another entry that was measured on the same device. An
    entry of ``strict`` (the shipped files, or one an overlay names) that breaks it is an
    error. Any other entry loses its marker instead: an overlay that corrected the measured
    model's figures in its own words (``measured`` left out) leaves the rest of its class
    as estimates, not a catalogue that cannot load."""
    for model_id, entry in list(entries.items()):
        broken = [d for d in entry.devices if d.measured_as is not None and not _measured_source(entries, entry, d)]
        if not broken:
            continue
        if model_id in strict:
            d = broken[0]
            raise CatalogueError(
                f"model '{model_id}': devices.{d.device}.measured_as names '{d.measured_as}', "
                f"which is not another model measured on {d.device}"
            )
        devices = tuple(d.model_copy(update={"measured_as": None}) if d in broken else d for d in entry.devices)
        entries[model_id] = entry.model_copy(update={"devices": devices})


def load(overlay_dir: Path | None = None) -> Catalogue:
    """The built-in catalogue with the overlay of ``overlay_dir`` (None: none).
    Raises ``CatalogueError``."""
    overlay = _overlay_files(overlay_dir) if overlay_dir is not None else []
    return build(_builtin_files(), overlay)


_CACHE: dict[Path | None, Catalogue] = {}


def cached(overlay_dir: Path | None = None) -> Catalogue:
    """``load`` once per process and overlay directory (the files do not change while
    a process runs; a changed overlay needs a restart)."""
    if overlay_dir not in _CACHE:
        _CACHE[overlay_dir] = load(overlay_dir)
    return _CACHE[overlay_dir]

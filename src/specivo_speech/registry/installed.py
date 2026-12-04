"""What is installed in the models directory, and what this process can load.

``specivo-speech models install <id>`` puts a model's files into ``MODELS_DIR/<id>/``
and writes a manifest there, ``installed.json``: the id, the pinned revision, every file
with its size and sha256, a conversion when there was one, the licence fields, the
licence acceptance (``licence_accepted``) and the time. A model is **installed** when its
manifest matches the catalogue entry (same revision and pinned files), every listed file
is present with its size, and, for a model whose licence needs an opt-in (``non_commercial``
or ``unknown`` use), the manifest records the acceptance of that same licence: the cheap
check a worker makes at start and with its heartbeat. ``models verify`` re-hashes the
files (``registry.install.verify``).

A model of a ``package`` artifact (Silero VAD inside the faster-whisper wheel) has no
manifest: it is installed when the file is present in the installed package.

A model is **loadable** here when it is installed, its adapter's library is importable,
and the catalogue lists the worker's device for it. Workers register the loadable ids;
the API routes only to those.
"""

from __future__ import annotations

import importlib.util
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from specivo_speech.core.models_dir import ModelNotInstalled, install_hint
from specivo_speech.registry.catalogue import Artifact, Catalogue, ModelEntry

MANIFEST = "installed.json"
MANIFEST_VERSION = 1

# The library each adapter imports when it loads (missing: the adapter is not offered).
ADAPTER_MODULES: dict[str, str] = {
    "faster-whisper": "faster_whisper",
    "gigaam": "gigaam",
    "wav2vec2-align": "whisperx",
    "pyannote": "pyannote.audio",
    "silero-vad": "faster_whisper",
}


class State(StrEnum):
    INSTALLED = "installed"
    MISSING = "missing"  # no manifest
    STALE = "stale"  # the manifest is of other pinned files (the catalogue entry changed)
    BROKEN = "broken"  # a listed file is missing or has another size
    # The licence needs an opt-in and the manifest does not record it for this licence
    # (installed before the rule, or the catalogue's licence changed since).
    UNACCEPTED = "unaccepted"


@dataclass(frozen=True)
class Status:
    state: State
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.state is State.INSTALLED


def model_dir(models_dir: Path, model_id: str) -> Path:
    return models_dir / model_id


def manifest_path(models_dir: Path, model_id: str) -> Path:
    return model_dir(models_dir, model_id) / MANIFEST


def read_manifest(models_dir: Path, model_id: str) -> dict[str, Any] | None:
    """The manifest, or None when there is none or it cannot be read as one."""
    try:
        data = json.loads(manifest_path(models_dir, model_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("id") == model_id else None


def pins(entry: ModelEntry) -> list[dict[str, Any]]:
    """The pinned source files of ``entry``, as a manifest records them."""
    return [
        {"artifact": i, "path": f.path, "size": f.size, "sha256": f.sha256}
        for i, artifact in enumerate(entry.artifacts)
        for f in artifact.files
    ]


def acceptance(entry: ModelEntry) -> dict[str, Any]:
    """What the manifest records when the operator accepted ``entry``'s licence."""
    return {"model": entry.id, "weights": entry.licence.weights, "use": entry.licence.use}


def licence_accepted(entry: ModelEntry, manifest: Mapping[str, Any]) -> bool:
    """The licence needs no opt-in, or ``manifest`` records its acceptance."""
    return not entry.licence.needs_opt_in or manifest.get("licence_accepted") == acceptance(entry)


def accept_hint(entry: ModelEntry) -> str:
    return f"specivo-speech models install --accept-licence {entry.id} {entry.id}"


def package_file(artifact: Artifact, path: str) -> Path | None:
    """Where a file of a ``package`` artifact is (``path`` starts with the package's
    import name), or None when the package is not installed."""
    spec = importlib.util.find_spec((artifact.package or "").split(".")[0])
    if spec is None or spec.origin is None:
        return None
    return Path(spec.origin).parent.parent / path


def _package_status(entry: ModelEntry) -> Status:
    for artifact in entry.artifacts:
        for f in artifact.files:
            where = package_file(artifact, f.path)
            if where is None:
                return Status(State.MISSING, f"package {artifact.package} is not installed")
            if not where.is_file() or where.stat().st_size != f.size:
                return Status(State.BROKEN, f"{f.path} is missing or has another size in the installed package")
    return Status(State.INSTALLED)


def bundled(entry: ModelEntry) -> bool:
    """Every artifact ships inside a Python package: nothing to download."""
    return bool(entry.artifacts) and all(a.source == "package" for a in entry.artifacts)


def listed_file(base: Path, item: Mapping[str, Any]) -> Path | None:
    """A manifest file's path inside the model's directory, or None when it would leave it."""
    path = str(item.get("path", ""))
    parts = path.split("/")
    if not path or path.startswith("/") or "\\" in path or any(p in ("", ".", "..") for p in parts):
        return None
    return base / path


def status(entry: ModelEntry, models_dir: Path) -> Status:
    """The cheap check: manifest against the catalogue, files present with their size."""
    if bundled(entry):
        return _package_status(entry)
    manifest = read_manifest(models_dir, entry.id)
    if manifest is None:
        return Status(State.MISSING)
    if manifest.get("source_files") != pins(entry):
        return Status(State.STALE, "installed from other pinned files than the catalogue lists; install it again")
    broken = _files_problem(model_dir(models_dir, entry.id), manifest)
    if broken:
        return Status(State.BROKEN, broken)
    if not licence_accepted(entry, manifest):
        return Status(
            State.UNACCEPTED,
            f"its licence ({entry.licence.describe()}) needs an opt-in the install did not record; "
            f"to keep it, run `{accept_hint(entry)}`",
        )
    return Status(State.INSTALLED)


def _files_problem(base: Path, manifest: Mapping[str, Any]) -> str:
    """The first listed file that is missing or has another size ("" when none)."""
    for f in manifest.get("files") or []:
        target = listed_file(base, f)
        if target is None:
            return f"the manifest lists a path outside the model's directory: {f.get('path')}"
        if not target.is_file() or target.stat().st_size != f.get("size"):
            return f"{f.get('path')} is missing or has another size"
    return ""


def adapter_available(entry: ModelEntry) -> bool:
    module = ADAPTER_MODULES.get(entry.adapter)
    if module is None:
        return False
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:  # a parent package is missing
        return False


def loadable(catalogue: Catalogue, models_dir: Path, device: str) -> list[ModelEntry]:
    """The entries this process can load on ``device``: installed, adapter importable,
    the device listed. Remote models are never loadable here."""
    return [
        e
        for e in catalogue
        if e.location == "local" and e.device(device) is not None and adapter_available(e) and status(e, models_dir).ok
    ]


def loadable_ids(catalogue: Catalogue, models_dir: Path, devices: Iterable[str]) -> list[str]:
    """The ids loadable on any of ``devices`` (a worker's recognition and diarization
    devices), in catalogue order."""
    found: set[str] = set()
    for device in devices:
        found.update(e.id for e in loadable(catalogue, models_dir, device))
    return [e.id for e in catalogue if e.id in found]


def require(entry: ModelEntry, models_dir: Path) -> Path:
    """The model's directory, or ``ModelNotInstalled`` naming the install command. Workers
    never download: a model that is not installed fails to load (a transient failure:
    the job's retry may find it once the operator has installed it)."""
    found = status(entry, models_dir)
    if found.state is State.UNACCEPTED:
        raise ModelNotInstalled(f"Model {entry.id} in MODELS_DIR {models_dir} is not loaded: {found.detail}.")
    if not found.ok:
        why = f" ({found.state}: {found.detail})" if found.detail else f" ({found.state})"
        raise ModelNotInstalled(
            f"Model {entry.id} is not installed in MODELS_DIR {models_dir}{why}. {install_hint(entry.id)}"
        )
    return model_dir(models_dir, entry.id)

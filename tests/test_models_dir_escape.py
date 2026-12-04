"""Nothing escapes the models directory: with HOME and the XDG directories on a read-only
directory and MODELS_DIR on a writable one, loading each stage adapter (its downloads
faked at the network step, tests/models_escape_probe.py) writes only under MODELS_DIR,
and every library cache resolves there."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

PROBE = Path(__file__).with_name("models_escape_probe.py")
_LIBRARIES = ("faster_whisper", "whisperx", "gigaam", "pyannote.audio", "transformers", "torchaudio")

pytestmark = [
    pytest.mark.skipif(
        any(importlib.util.find_spec(name.split(".")[0]) is None for name in _LIBRARIES),
        reason="needs the engine libraries (daemon-cpu extra)",
    ),
    pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes to read-only directories"),
]

# Variables of the parent that would point a library elsewhere: the child starts without them.
_CLEARED = (
    "HF_HOME",
    "HF_HUB_CACHE",
    "HF_ASSETS_CACHE",
    "HF_XET_CACHE",
    "HUGGINGFACE_HUB_CACHE",
    "TRANSFORMERS_CACHE",
    "TORCH_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_CONFIG_HOME",
    "HF_HUB_OFFLINE",
    "MODELS_READ_ONLY",
    "MPLCONFIGDIR",
    "NLTK_DATA",
)


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file() or p.is_symlink()]


@pytest.fixture(scope="module")
def probe_run(tmp_path_factory):
    """One probe run (it imports torch and friends) for the whole module."""
    tmp_path = tmp_path_factory.mktemp("escape")
    home = tmp_path / "home"
    for sub in (".cache", ".config", ".local/share"):
        (home / sub).mkdir(parents=True)
    models = tmp_path / "models"
    env = {k: v for k, v in os.environ.items() if k not in _CLEARED}
    env.update(
        HOME=str(home),
        XDG_CACHE_HOME=str(home / ".cache"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local/share"),
        MODELS_DIR=str(models),
        PYTHONDONTWRITEBYTECODE="1",
    )
    locked = [home, *(p for p in home.rglob("*") if p.is_dir())]
    for d in locked:
        d.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        proc = subprocess.run(
            [sys.executable, str(PROBE)], env=env, capture_output=True, text=True, timeout=600, check=False
        )
    finally:
        for d in locked:
            d.chmod(stat.S_IRWXU)
    assert proc.returncode == 0, proc.stderr[-3000:]
    return home, models, json.loads(proc.stdout.strip().splitlines()[-1])


def test_every_adapter_writes_only_under_models_dir(probe_run):
    home, models, report = probe_run
    assert _files(home) == []
    outcomes = report["outcomes"]
    assert outcomes["silero"] == "loaded"  # the ONNX file in the wheel: no download
    assert outcomes["punkt"] == "loaded"  # the fake download returns as NLTK's does
    for name in ("whisper", "gigaam", "punkt", "aligner-en", "aligner-th", "pyannote"):
        assert report["written"].get(name), f"{name} downloaded nothing: {outcomes[name]}"
        assert "PermissionError" not in outcomes[name], outcomes[name]
    written = [Path(p) for paths in report["written"].values() for p in paths]
    assert all(p.is_relative_to(models) for p in written), written
    assert set(written) == set(_files(models))  # a library may ask for one file twice


def test_each_library_writes_into_its_own_cache(probe_run):
    _, models, report = probe_run
    first = {name: Path(paths[0]) for name, paths in report["written"].items()}
    hub = models / "huggingface" / "hub"
    assert first["whisper"].is_relative_to(hub / "models--Systran--faster-whisper-base")
    assert first["aligner-th"].is_relative_to(hub)
    assert first["pyannote"].is_relative_to(hub / "models--pyannote--speaker-diarization-community-1")
    assert first["aligner-en"].is_relative_to(models / "torch" / "hub" / "checkpoints")
    assert first["gigaam"] == models / "gigaam" / "v4_ctc.ckpt"
    assert first["punkt"].is_relative_to(models / "nltk_data" / "tokenizers" / "punkt_tab")


def test_every_cache_variable_resolves_under_models_dir(probe_run):
    _, models, report = probe_run
    assert Path(report["models_dir"]) == models
    resolved = {k: Path(v) for k, v in report["resolved"].items()}
    assert resolved["HF_HOME"] == models / "huggingface"
    assert resolved["HF_HUB_CACHE"] == models / "huggingface" / "hub"
    assert resolved["torch.hub"] == models / "torch" / "hub"
    assert resolved["nltk.data.path[0]"] == models / "nltk_data"
    assert all(p.is_relative_to(models) for p in resolved.values()), resolved

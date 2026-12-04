"""The models directory: the one place model weights and library caches live.

Every process that loads or fetches models (the batch daemon of the inference pool,
the realtime worker, ``specivo-speech fetch-models``) calls ``prepare()`` first, before
any ML library is imported. It

- points every library cache at ``MODELS_DIR`` by setting the variables the libraries
  read when they are imported (``cache_environment``): Hugging Face (faster-whisper,
  the wav2vec2 aligners of transformers, pyannote), torch hub (the torchaudio
  aligners), NLTK (the sentence splitter WhisperX's alignment uses) and XDG for
  anything else that follows it. GigaAM ignores the environment; its adapter passes
  ``gigaam_dir()`` itself;
- checks that the process may use the directory: writable (models are downloaded on
  first use), or readable with ``MODELS_READ_ONLY=true``. Otherwise it raises
  ``ModelsDirError`` with the fix (a container runs as uid 10005).

With ``MODELS_READ_ONLY=true`` nothing is downloaded (``HF_HUB_OFFLINE=1``, local files
only), and a model that is not in the directory fails to load with ``ModelNotInstalled``,
whose message says how to fetch it.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path

from specivo_speech.core.settings import ConfigurationError, EngineSettings, load_engine_settings

log = logging.getLogger("models_dir")

# Where each library's files go, under MODELS_DIR.
HUGGINGFACE = "huggingface"
TORCH = "torch"
GIGAAM = "gigaam"
XDG_CACHE = "cache"
NLTK = "nltk_data"
CACHE_SUBDIRS = (HUGGINGFACE, TORCH, GIGAAM, XDG_CACHE, NLTK)
# NLTK's sentence splitter, which WhisperX's alignment loads (and would download into
# ~/nltk_data at job time when it is missing).
PUNKT = "punkt_tab"

# The user of the images (Dockerfile).
CONTAINER_UID = 10005

# Inherited variables that would send a library's files somewhere else: removed.
_LEGACY_CACHE_VARS = (
    "HUGGINGFACE_HUB_CACHE",
    "TRANSFORMERS_CACHE",
    "PYTORCH_TRANSFORMERS_CACHE",
    "PYTORCH_PRETRAINED_BERT_CACHE",
)

# Modules that read their cache variables once, when they are imported.
_READS_AT_IMPORT = (
    "huggingface_hub",
    "transformers",
    "torch",
    "torchaudio",
    "faster_whisper",
    "whisperx",
    "pyannote",
    "nltk",
)


class ModelsDirError(ConfigurationError):
    """The models directory cannot be used by this process (the message says why and how to fix it)."""


class ModelNotInstalled(RuntimeError):
    """A model is not in the read-only models directory. Not a property of the file: the
    job's retry may find it once the operator has fetched it."""


def gigaam_dir(models_dir: Path) -> Path:
    """GigaAM's download root (the package itself would use ``~/.cache/gigaam``)."""
    return models_dir / GIGAAM


def cache_environment(models_dir: Path, read_only: bool) -> dict[str, str]:
    """The cache variables that put every library's files under ``models_dir``."""
    hf = models_dir / HUGGINGFACE
    env = {
        # Hugging Face hub: faster-whisper, transformers (wav2vec2 aligners), pyannote.
        "HF_HOME": hf,
        "HF_HUB_CACHE": hf / "hub",
        "HF_ASSETS_CACHE": hf / "assets",
        "HF_XET_CACHE": hf / "xet",
        # torch hub: torchaudio's aligner bundles (hub/checkpoints).
        "TORCH_HOME": models_dir / TORCH,
        # Anything else that follows the XDG base directories for its cache.
        "XDG_CACHE_HOME": models_dir / XDG_CACHE,
        # NLTK searches it first (and downloads into it, see ensure_punkt).
        "NLTK_DATA": models_dir / NLTK,
    }
    out = {name: str(path) for name, path in env.items()}
    if read_only:
        out["HF_HUB_OFFLINE"] = "1"
    return out


def apply_environment(models_dir: Path, read_only: bool) -> None:
    """Set the cache variables in this process (before any ML import), and turn off
    pyannote's usage metrics and the hub's telemetry unless the operator chose otherwise.
    A writable directory clears an inherited ``HF_HUB_OFFLINE`` (downloads are what it
    is writable for)."""
    loaded = sorted(name for name in _READS_AT_IMPORT if name in sys.modules)
    if loaded:
        log.warning("ML modules imported before the models directory was set: %s", ", ".join(loaded))
    for name in _LEGACY_CACHE_VARS:
        os.environ.pop(name, None)
    if not read_only:
        os.environ.pop("HF_HUB_OFFLINE", None)
    os.environ.update(cache_environment(models_dir, read_only))
    os.environ.setdefault("PYANNOTE_METRICS_ENABLED", "false")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")


def prepare(settings: EngineSettings | None = None, *, writable: bool | None = None) -> Path:
    """Check the models directory and point every library cache at it; returns it.

    ``writable``: True for ``fetch-models`` (always writes), None to follow
    ``MODELS_READ_ONLY``. Raises ``ModelsDirError``.
    """
    settings = settings or load_engine_settings()
    read_only = settings.models_read_only if writable is None else not writable
    models_dir = settings.models_dir
    check_access(models_dir, read_only)
    apply_environment(models_dir, read_only)
    log.info("Models directory: %s (%s)", models_dir, "read-only" if read_only else "read-write")
    return models_dir


# -- the start-up check --------------------------------------------------------


def _who() -> str:
    getuid, getgid = getattr(os, "getuid", None), getattr(os, "getgid", None)
    if getuid is None or getgid is None:  # not POSIX
        return "this process"
    return f"uid {getuid()} (gid {getgid()})"


def _fix(models_dir: Path) -> str:
    return (
        f"Fix: give the directory to the user the process runs as. In a container (uid {CONTAINER_UID}), "
        f"on the host: sudo chown -R {CONTAINER_UID}:{CONTAINER_UID} <the host directory mounted at {models_dir}, "
        'MODELS_HOST_DIR in compose>; or run the service as the directory\'s owner (user: "<uid>:<gid>" in compose). '
        'Natively: chown -R "$USER" on it, or set MODELS_DIR to a directory of your own.'
    )


def check_access(models_dir: Path, read_only: bool) -> None:
    """Writable (creating it when missing), or readable when ``read_only``."""
    if read_only:
        _check_readable(models_dir)
    else:
        _check_writable(models_dir)


def _check_readable(models_dir: Path) -> None:
    if not models_dir.is_dir():
        raise ModelsDirError(
            f"MODELS_DIR {models_dir} does not exist, and MODELS_READ_ONLY=true means nothing is downloaded into "
            "it. Fetch the models first with `specivo-speech fetch-models` (with write access to the directory), "
            "or set MODELS_READ_ONLY=false."
        )
    # The directory first: its entries cannot even be listed when it is unreadable.
    if not os.access(models_dir, os.R_OK | os.X_OK):
        unreadable = [models_dir]
    else:
        unreadable = [d for d in _cache_subdirs(models_dir) if not os.access(d, os.R_OK | os.X_OK)]
    if unreadable:
        raise ModelsDirError(
            f"MODELS_DIR {models_dir}: {', '.join(map(str, unreadable))} cannot be read by {_who()} "
            f"(MODELS_READ_ONLY=true). {_fix(models_dir)}"
        )


def _check_writable(models_dir: Path) -> None:
    """Only the directory and its cache subdirectories are checked: a deeper entry owned
    by someone else (an old copy) fails when it is used; ``chown -R`` fixes both."""
    try:
        models_dir.mkdir(parents=True, exist_ok=True)
        # NLTK downloads only into a directory that exists (else into ~/nltk_data).
        (models_dir / NLTK).mkdir(exist_ok=True)
        # A real write: access() is not reliable on every mount (root squash, ACLs).
        fd, probe = tempfile.mkstemp(prefix=".write-check-", dir=models_dir)
        os.close(fd)
        os.unlink(probe)
    except OSError as exc:
        raise ModelsDirError(
            f"MODELS_DIR {models_dir} is not writable by {_who()} ({exc.strerror or exc}); models are downloaded "
            f"into it on first use. {_fix(models_dir)} For a read-only mount (:ro) fetch the models ahead of time "
            "with `specivo-speech fetch-models` and set MODELS_READ_ONLY=true."
        ) from exc
    locked = [d for d in _cache_subdirs(models_dir) if not os.access(d, os.W_OK | os.X_OK)]
    if locked:
        raise ModelsDirError(
            f"MODELS_DIR {models_dir}: {', '.join(map(str, locked))} is not writable by {_who()}. {_fix(models_dir)}"
        )


def _cache_subdirs(models_dir: Path) -> list[Path]:
    return [models_dir / name for name in CACHE_SUBDIRS if (models_dir / name).is_dir()]


# -- a model that is not there -------------------------------------------------


def not_installed(what: str, models_dir: Path, fetch_hint: str) -> ModelNotInstalled:
    return ModelNotInstalled(
        f"{what} is not in MODELS_DIR {models_dir}, which is read-only (MODELS_READ_ONLY=true), so it is not "
        f"downloaded. {fetch_hint}"
    )


def fetch_hint(model_id: str | None) -> str:
    """How to get a model into the directory."""
    if model_id:
        return (
            f"Fetch it with `specivo-speech fetch-models {model_id}` (with write access to the directory), "
            "or set MODELS_READ_ONLY=false to download it on first use."
        )
    return (
        "`specivo-speech fetch-models` does not fetch this kind of model yet: run the worker once with "
        "MODELS_READ_ONLY=false and write access, so it is downloaded on first use."
    )


@contextlib.contextmanager
def loading(what: str, model_id: str | None = None, settings: EngineSettings | None = None) -> Generator[None]:
    """Around a library's load: with a read-only directory, a missing file (the library's
    ``OSError``: not in the cache, offline, cannot write) becomes ``ModelNotInstalled``."""
    settings = settings or load_engine_settings()
    try:
        yield
    except OSError as exc:
        if not settings.models_read_only:
            raise
        raise not_installed(what, settings.models_dir, fetch_hint(model_id)) from exc


def ensure_punkt(settings: EngineSettings | None = None) -> str:
    """NLTK's ``punkt_tab`` under ``MODELS_DIR/nltk_data``, downloaded there when it is
    missing and the directory is writable; ``ModelNotInstalled`` when it is read-only.
    Returns "present" or "downloaded". (A copy elsewhere on NLTK's path is not used:
    nothing of the models may live outside the directory.)"""
    import nltk

    settings = settings or load_engine_settings()
    root = settings.models_dir / NLTK
    try:
        nltk.data.find(f"tokenizers/{PUNKT}", paths=[str(root)])
        return "present"
    except LookupError:
        pass
    if settings.models_read_only:
        raise not_installed(
            f"NLTK's {PUNKT} sentence splitter (used by the aligner)",
            settings.models_dir,
            "Fetch it with `specivo-speech fetch-models` and a Whisper model id (with write access to the "
            "directory), or set MODELS_READ_ONLY=false to download it on first use.",
        )
    root.mkdir(parents=True, exist_ok=True)
    if not nltk.download(PUNKT, download_dir=str(root), quiet=True):
        raise OSError(f"download of NLTK's {PUNKT} into {root} failed")
    return "downloaded"

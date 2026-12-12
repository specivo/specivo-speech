"""The models directory: the one place model weights and library caches live.

Every process that loads or installs models (the batch daemon of the inference pool,
the realtime worker, ``specivo-speech models``) calls ``prepare()`` first, before any ML
library is imported. It

- points every library cache at ``MODELS_DIR`` by setting the variables the libraries
  read when they are imported (``cache_environment``): Hugging Face (faster-whisper,
  the wav2vec2 aligners of transformers, pyannote), torch hub (the torchaudio
  aligners), NLTK (the sentence splitter WhisperX's alignment uses) and XDG for
  anything else that follows it. The installed models themselves live in
  ``MODELS_DIR/<id>/`` and are loaded from there by path; the caches only catch what
  a library would otherwise write elsewhere;
- checks that the process may use the directory: readable with ``MODELS_READ_ONLY=true``
  (the default for workers), writable otherwise and always for ``models install``.
  Otherwise it raises ``ModelsDirError`` with the fix (a container runs as uid 10005);
- checks that nobody but the operator can change what is in it (``core.operator_only``:
  everything owned by the service's account or root, no group or other write, no
  symbolic link out of it), since the weights it holds are loaded and some loaders run
  code. A read-only mount changes neither owners nor modes, so the rule is the same for
  workers and for ``models install``, which also clears the group and other write bits
  from its umask so that what it writes passes.

Workers never download a model: models are installed ahead of time into
``MODELS_DIR/<id>/`` (``registry.install``), and one that is not there fails to load with
``ModelNotInstalled``, whose message names the install command. With
``MODELS_READ_ONLY=true`` the hub libraries are also kept offline (``HF_HUB_OFFLINE=1``).
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path

from specivo_speech.core import operator_only
from specivo_speech.core.error_text import OwnMessage
from specivo_speech.core.settings import ConfigurationError, EngineSettings, load_engine_settings

log = logging.getLogger("models_dir")

# Where each library's files go, under MODELS_DIR.
HUGGINGFACE = "huggingface"
TORCH = "torch"
XDG_CACHE = "cache"
NLTK = "nltk_data"
CACHE_SUBDIRS = (HUGGINGFACE, TORCH, XDG_CACHE, NLTK)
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


class ModelNotInstalled(OwnMessage, RuntimeError):
    """A model is not installed in the models directory. Not a property of the file: the
    job's retry may find it once the operator has installed it."""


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

    ``writable``: True for ``models install`` (always writes), None to follow
    ``MODELS_READ_ONLY``. Raises ``ModelsDirError``.
    """
    settings = settings or load_engine_settings()
    read_only = settings.models_read_only if writable is None else not writable
    models_dir = settings.models_dir
    if not read_only:
        _no_group_or_other_write()  # before check_access, which may create the directory
    check_access(models_dir, read_only)
    # The resolved path for the cache variables (the check covers every link on the way).
    models_dir = operator_only.check(models_dir, "MODELS_DIR", ModelsDirError)
    apply_environment(models_dir, read_only)
    log.info("Models directory: %s (%s)", models_dir, "read-only" if read_only else "read-write")
    return models_dir


# -- the start-up check --------------------------------------------------------


def _who() -> str:
    getuid, getgid = getattr(os, "getuid", None), getattr(os, "getgid", None)
    if getuid is None or getgid is None:  # not POSIX
        return "this process"
    return f"uid {getuid()} (gid {getgid()})"


def _access_fix(models_dir: Path) -> str:
    return (
        f"Fix: give the directory to the user the process runs as. In a container (uid {CONTAINER_UID}), "
        f"on the host: sudo chown -R {CONTAINER_UID}:{CONTAINER_UID} <the host directory mounted at {models_dir}, "
        'MODELS_HOST_DIR in compose>; or run the service as the directory\'s owner (user: "<uid>:<gid>" in compose). '
        'Natively: chown -R "$USER" on it, or set MODELS_DIR to a directory of your own.'
    )


def _ownership_fix(root: Path) -> str:
    getuid = getattr(os, "getuid", None)
    if getuid is None:  # not POSIX
        return f"Fix: chmod -R go-w on {root}."
    return operator_only.fix(root, getuid())


def check_access(models_dir: Path, read_only: bool) -> None:
    """Writable (creating it when missing), or readable when ``read_only``."""
    if read_only:
        _check_readable(models_dir)
    else:
        _check_writable(models_dir)


def _check_readable(models_dir: Path) -> None:
    if not models_dir.is_dir():
        raise ModelsDirError(
            f"MODELS_DIR {models_dir} does not exist. Install the models first with "
            "`specivo-speech models install <model id> ...` (with write access to the directory); workers only "
            "read it (MODELS_READ_ONLY=true)."
        )
    # The directory first: its entries cannot even be listed when it is unreadable.
    if not os.access(models_dir, os.R_OK | os.X_OK):
        unreadable = [models_dir]
    else:
        unreadable = [d for d in _cache_subdirs(models_dir) if not os.access(d, os.R_OK | os.X_OK)]
    if unreadable:
        raise ModelsDirError(
            f"MODELS_DIR {models_dir}: {', '.join(map(str, unreadable))} cannot be read by {_who()} "
            f"(MODELS_READ_ONLY=true). {_access_fix(models_dir)}"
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
            f"MODELS_DIR {models_dir} is not writable by {_who()} ({exc.strerror or exc}). {_access_fix(models_dir)} "
            "Workers need only read access: mount it read-only (:ro) with MODELS_READ_ONLY=true (the default), and "
            "install models with `specivo-speech models install` from a service with write access."
        ) from exc
    locked = [d for d in _cache_subdirs(models_dir) if not os.access(d, os.W_OK | os.X_OK)]
    if locked:
        raise ModelsDirError(
            f"MODELS_DIR {models_dir}: {', '.join(map(str, locked))} is not writable by {_who()}. "
            f"{_access_fix(models_dir)}"
        )


def _no_group_or_other_write() -> None:
    """What this process writes gets no group or other write bit (a umask of 002 would
    give it one, and the next start would refuse the directory)."""
    os.umask(os.umask(0o022) | 0o022)


def _cache_subdirs(models_dir: Path) -> list[Path]:
    return [models_dir / name for name in CACHE_SUBDIRS if (models_dir / name).is_dir()]


# -- a model that is not there -------------------------------------------------


def not_installed(what: str, models_dir: Path, hint: str) -> ModelNotInstalled:
    return ModelNotInstalled(f"{what} is not installed in MODELS_DIR {models_dir}; workers never download. {hint}")


def install_hint(model_id: str | None) -> str:
    """How to get a model into the directory."""
    if model_id:
        return f"Install it with `specivo-speech models install {model_id}` (with write access to the directory)."
    return "Install it with `specivo-speech models install <model id>` (with write access to the directory)."


@contextlib.contextmanager
def loading(what: str, model_id: str | None = None, settings: EngineSettings | None = None) -> Generator[None]:
    """Around a library's load from the models directory: a missing file (the library's
    ``OSError``) becomes ``ModelNotInstalled``, naming the install command."""
    settings = settings or load_engine_settings()
    try:
        yield
    except OSError as exc:
        hint = f"{install_hint(model_id)} `specivo-speech models verify` checks what is there."
        raise not_installed(what, settings.models_dir, hint) from exc


def ensure_punkt(settings: EngineSettings | None = None, *, download: bool = False) -> str:
    """NLTK's ``punkt_tab`` under ``MODELS_DIR/nltk_data``. Missing: downloaded there with
    ``download`` (``models install`` of an aligner), else ``ModelNotInstalled`` (a worker
    never downloads). Returns "present" or "downloaded". (A copy elsewhere on NLTK's
    path is not used: nothing of the models may live outside the directory.)"""
    import nltk

    settings = settings or load_engine_settings()
    root = settings.models_dir / NLTK
    try:
        nltk.data.find(f"tokenizers/{PUNKT}", paths=[str(root)])
        return "present"
    except LookupError:
        pass
    if (root / "tokenizers" / PUNKT).is_dir():
        # There but refused: NLTK reads no data that another account owns or can write to.
        raise ModelsDirError(
            f"NLTK refuses {root / 'tokenizers' / PUNKT}: it reads data only from directories and files "
            f"owned by the user it runs as ({_who()}) or root, with no group or world write bit. "
            f"{_ownership_fix(root)}"
        )
    if not download:
        raise not_installed(
            f"NLTK's {PUNKT} sentence splitter (used by the aligner)",
            settings.models_dir,
            "`specivo-speech models install <aligner id>` installs it with the aligner.",
        )
    root.mkdir(parents=True, exist_ok=True)
    if not nltk.download(PUNKT, download_dir=str(root), quiet=True):
        raise OSError(f"download of NLTK's {PUNKT} into {root} failed")
    return "downloaded"

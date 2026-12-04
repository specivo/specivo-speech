"""Download model weights ahead of time, into the models directory (``MODELS_DIR``).

A container that runs the models may sit on an internal network with no way out, or
mount the models directory read-only (``MODELS_READ_ONLY=true``), so it cannot download
weights on first use. Run this once, from a container that can reach the internet and
mounts the same directory read-write, before the services start::

    specivo-speech fetch-models                  # the models of REALTIME_MODEL and DEFAULT_MODEL
    specivo-speech fetch-models gigaam-v4-ctc    # named model ids

Recognisers are fetched: GigaAM (the checkpoint, plus its voice-activity model) into
``MODELS_DIR/gigaam``, Whisper (the faster-whisper files) into the Hugging Face cache
under ``MODELS_DIR/huggingface``, exactly where the engines look. Aligners and the
diarizer still download on first use (models install, later, fetches them too). The
command always needs write access, whatever ``MODELS_READ_ONLY`` says. Files already
present (with the right checksum, for GigaAM) are left alone; a GigaAM file with a
wrong checksum (an interrupted download) is fetched again. Exits non-zero on any failure.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sys
from pathlib import Path

from specivo_speech.core import models_dir
from specivo_speech.registry import model_registry as reg

log = logging.getLogger("fetch_models")

# GigaAM's voice-activity model: transcribe_longform() loads it for audio over ~25 s.
GIGAAM_VAD = "vad"
# Default of RealtimeSettings.model, used when REALTIME_MODEL is empty.
_REALTIME_DEFAULT = "gigaam-v4-ctc"


class FetchError(RuntimeError):
    pass


def default_model_ids() -> list[str]:
    """REALTIME_MODEL and DEFAULT_MODEL (with their defaults), without repeats."""
    from specivo_speech.core.settings import RealtimeSettings, load_daemon_settings

    ids = [RealtimeSettings().model or _REALTIME_DEFAULT, load_daemon_settings().default_model or reg.DEFAULT_MODEL_ID]
    return list(dict.fromkeys(ids))


def gigaam_files(spec: reg.ModelSpec) -> list[str]:
    return [spec.weights or "v4_ctc", GIGAAM_VAD]


def md5_of(path: Path) -> str:
    """MD5 in 1 MB chunks (the package's ``hash_path`` reads the whole file into memory,
    450 MB for v4_ctc, too much for a small one-off container)."""
    digest = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_gigaam(name: str, root: Path) -> str:
    """Make sure ``<root>/<name>.ckpt`` exists with the package's checksum.

    Uses the package's own download helper and checksums (gigaam 1.0.0:
    ``_download_model``, ``_MODEL_HASHES``; private names, pinned package), so the file
    lands exactly where the adapter's ``gigaam.load_model(name, download_root=root)``
    looks for it. Returns "present" or "downloaded".
    """
    import gigaam

    path = root / f"{name}.ckpt"
    expected = gigaam._MODEL_HASHES.get(name)

    if path.exists():
        if expected is None or md5_of(path) == expected:
            return "present"
        log.warning("%s has a wrong checksum (interrupted download?); fetching again", path)
        path.unlink()

    try:
        _, downloaded = gigaam._download_model(name, str(root))
    except Exception as exc:
        raise FetchError(f"download of GigaAM '{name}' failed: {exc}") from exc
    if expected is not None and md5_of(Path(downloaded)) != expected:
        Path(downloaded).unlink(missing_ok=True)
        raise FetchError(f"GigaAM '{name}' downloaded with a wrong checksum")
    return "downloaded"


def fetch_whisper(spec: reg.ModelSpec) -> str:
    """Make sure the faster-whisper files of ``spec`` are in the Hugging Face cache
    (``HF_HUB_CACHE``, set under MODELS_DIR by ``models_dir.prepare``), where the
    adapter's ``WhisperModel`` loads them from. Returns "present" or "downloaded"."""
    from faster_whisper.utils import download_model

    name = reg.whisper_model_name(spec)
    try:
        download_model(name, local_files_only=True)
        return "present"
    except Exception:  # not in the cache (huggingface_hub's LocalEntryNotFoundError)
        pass
    try:
        download_model(name)
    except Exception as exc:
        raise FetchError(f"download of Whisper '{name}' failed: {exc}") from exc
    return "downloaded"


def _fetch_gigaam_files(spec: reg.ModelSpec, root: Path, done: set[str]) -> int:
    failures = 0
    for name in gigaam_files(spec):
        if name in done:
            continue
        done.add(name)
        try:
            print(f"{spec.id}: {name}.ckpt {fetch_gigaam(name, root)}")
        except Exception as exc:
            print(f"{spec.id}: {name}.ckpt FAILED: {exc}", file=sys.stderr)
            failures += 1
    return failures


def _fetch_whisper_files(spec: reg.ModelSpec) -> int:
    """The Whisper files, and NLTK's sentence splitter its aligner needs."""
    failures = 0
    for what, step in (("weights", lambda: fetch_whisper(spec)), (models_dir.PUNKT, models_dir.ensure_punkt)):
        try:
            print(f"{spec.id}: {what} {step()}")
        except Exception as exc:
            print(f"{spec.id}: {what} FAILED: {exc}", file=sys.stderr)
            failures += 1
    return failures


def installed_defaults(model_ids: list[str]) -> list[str]:
    """The default ids whose engine library is in this image (an image without GigaAM,
    such as ``cuda``, skips REALTIME_MODEL's default with a note). Ids named on the
    command line are never skipped."""
    kept = []
    for model_id in model_ids:
        spec = reg.get(model_id)
        if spec is not None and not reg.engine_installed(spec):
            print(f"{model_id}: skipped, engine '{spec.engine}' is not installed here (name it to fetch it anyway)")
            continue
        kept.append(model_id)
    return kept


def fetch(model_ids: list[str], root: Path) -> int:
    """Fetch weights for ``model_ids`` into the models directory ``root`` (its cache
    variables already set); returns the number of failures."""
    failures = 0
    done: set[str] = set()
    for model_id in model_ids:
        spec = reg.get(model_id)
        if spec is None:
            print(f"{model_id}: unknown model id", file=sys.stderr)
            failures += 1
        elif spec.engine == "gigaam":
            failures += _fetch_gigaam_files(spec, models_dir.gigaam_dir(root), done)
        elif spec.engine == "whisperx":
            failures += _fetch_whisper_files(spec)
        else:
            print(f"{model_id}: engine '{spec.engine}' fetches its weights itself when it loads")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="specivo-speech fetch-models",
        description="Download model weights into the models directory (MODELS_DIR; needs write access).",
    )
    parser.add_argument("models", nargs="*", help="model ids (default: REALTIME_MODEL and DEFAULT_MODEL)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # Before any ML import: the libraries read their cache variables when imported.
    root = models_dir.prepare(writable=True)
    failures = fetch(args.models or installed_defaults(default_model_ids()), root)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

"""Download model weights ahead of time, into the cache the engine reads.

A container that runs the models may sit on an internal network with no way out, so it
cannot download weights on first use. Run this once, from a container that can reach
the internet and shares the cache volume, before the services start::

    specivo-speech fetch-models                  # the models of REALTIME_MODEL and DEFAULT_MODEL
    specivo-speech fetch-models gigaam-v4-ctc    # named model ids

Only GigaAM weights are fetched here (the checkpoint, plus the voice-activity model that
long-form transcription needs). Other engines fetch their own weights when they load.
Files already present with the right checksum are left alone; a file with a wrong
checksum (an interrupted download) is fetched again. Exits non-zero on any failure.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sys
from pathlib import Path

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


def fetch_gigaam(name: str, cache_dir: Path | None = None) -> str:
    """Make sure ``<cache>/<name>.ckpt`` exists with the package's checksum.

    Uses the package's own download helper and checksums (gigaam 1.0.0:
    ``_download_model``, ``_MODEL_HASHES``, ``_CACHE_DIR``; private names, pinned
    package), so the file lands exactly where ``gigaam.load_model(name)`` looks for it.
    Returns "present" or "downloaded".
    """
    import gigaam

    root = Path(cache_dir or gigaam._CACHE_DIR)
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


def fetch(model_ids: list[str], cache_dir: Path | None = None) -> int:
    """Fetch weights for ``model_ids``; returns the number of failures."""
    failures = 0
    done: set[str] = set()
    for model_id in model_ids:
        spec = reg.get(model_id)
        if spec is None:
            print(f"{model_id}: unknown model id", file=sys.stderr)
            failures += 1
            continue
        if spec.engine != "gigaam":
            print(f"{model_id}: engine '{spec.engine}' fetches its weights itself when it loads")
            continue
        for name in gigaam_files(spec):
            if name in done:
                continue
            done.add(name)
            try:
                state = fetch_gigaam(name, cache_dir)
                print(f"{model_id}: {name}.ckpt {state}")
            except Exception as exc:
                print(f"{model_id}: {name}.ckpt FAILED: {exc}", file=sys.stderr)
                failures += 1
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="specivo-speech fetch-models", description="Download model weights into the engine cache."
    )
    parser.add_argument("models", nargs="*", help="model ids (default: REALTIME_MODEL and DEFAULT_MODEL)")
    parser.add_argument(
        "--cache-dir", type=Path, default=None, help="GigaAM cache directory (default: the package's, ~/.cache/gigaam)"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    failures = fetch(args.models or default_model_ids(), args.cache_dir)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

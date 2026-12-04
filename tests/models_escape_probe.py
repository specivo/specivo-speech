"""Run by tests/test_models_dir_escape.py in a fresh interpreter (never imported by pytest).

Prepares the models directory from the environment (``MODELS_DIR``), "installs" one
model per adapter (a manifest and small fake files at the pinned paths, as ``models
install`` leaves them), installs NLTK's sentence splitter as ``models install`` of an
aligner does, then loads each stage adapter through its real loading code. The last step
of each library's download (the function that would fetch bytes over the network) is
replaced by a fake that writes a small file where the library asked for it and stops the
load: a worker must never get there. Prints JSON: where each library's cache resolves,
which files the fakes wrote, and how each load ended.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from specivo_speech.core import models_dir


class Fetched(Exception):  # noqa: N818 (an outcome)
    """A fake download wrote its file: the load stops here."""


written: dict[str, list[str]] = {}
current = ["?"]


def _store(path: str | Path) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"fake weights")
    written.setdefault(current[0], []).append(str(target))


def _write(path: str | Path) -> None:
    _store(path)
    raise Fetched(str(path))


def _patch_downloads() -> None:
    import gigaam
    import huggingface_hub
    import nltk
    import pyannote.audio.utils.hf_hub as pyannote_hub
    import torch.hub
    import transformers.utils.hub as transformers_hub
    from huggingface_hub import constants
    from huggingface_hub.file_download import repo_folder_name

    def hub_file(repo_id: str, filename: str, cache_dir: Any = None, subfolder: str | None = None) -> Path:
        root = Path(cache_dir or constants.HF_HUB_CACHE) / repo_folder_name(repo_id=repo_id, repo_type="model")
        return root / "snapshots" / "fake" / (subfolder or "") / filename

    def snapshot_download(repo_id: str, *args: Any, cache_dir: Any = None, **kwargs: Any) -> str:
        _write(hub_file(repo_id, "model.bin", cache_dir))
        return ""

    def hf_hub_download(repo_id: str, filename: str, *args: Any, cache_dir: Any = None, **kwargs: Any) -> str:
        _write(hub_file(repo_id, filename, cache_dir, kwargs.get("subfolder")))
        return ""

    def download_url_to_file(url: str, dst: str, *args: Any, **kwargs: Any) -> None:
        _write(dst)

    def gigaam_download_file(url: str, file_path: str, *args: Any, **kwargs: Any) -> str:
        if Path(file_path).exists():  # as the real one: a file that is there is not fetched
            return file_path
        _write(file_path)
        return file_path

    # The fakes take what the real functions take; ty compares the full signatures.
    def nltk_download(package: str, download_dir: str | None = None, **kwargs: Any) -> bool:
        # Returns as the real one does, so an aligner's load goes on to its model.
        root = Path(download_dir or nltk.downloader.Downloader().default_download_dir())
        _store(root / "tokenizers" / package / "english.pickle")
        return True

    nltk.download = nltk_download  # ty: ignore[invalid-assignment] (NLTK's sentence splitter)
    huggingface_hub.snapshot_download = snapshot_download  # ty: ignore[invalid-assignment] (faster-whisper)
    transformers_hub.hf_hub_download = hf_hub_download  # ty: ignore[invalid-assignment] (aligners)
    pyannote_hub.hf_hub_download = hf_hub_download  # ty: ignore[invalid-assignment] (pyannote)
    torch.hub.download_url_to_file = download_url_to_file  # ty: ignore[invalid-assignment] (torchaudio)
    gigaam._download_file = gigaam_download_file  # ty: ignore[invalid-assignment] (gigaam)


def _resolved() -> dict[str, str]:
    import huggingface_hub.constants as hf
    import nltk
    import torch.hub

    out = {
        "nltk.data.path[0]": nltk.data.path[0],
        "HF_HOME": hf.HF_HOME,
        "HF_HUB_CACHE": hf.HF_HUB_CACHE,
        "HF_ASSETS_CACHE": hf.HF_ASSETS_CACHE,
        "torch.hub": torch.hub.get_dir(),
    }
    xet = getattr(hf, "HF_XET_CACHE", None)
    if xet:
        out["HF_XET_CACHE"] = xet
    return {k: str(v) for k, v in out.items()}


LOADED = {
    "whisper": "whisper-base",
    "gigaam": "gigaam-v4-ctc",
    "aligner-en": "wav2vec2-base-960h-en",
    "aligner-th": "wav2vec2-large-xlsr-53-th",
    "pyannote": "pyannote-community-1",
}


def _fake_install(root: Path) -> None:
    """Each model of ``LOADED`` as an install leaves it, with fake bytes for the files."""
    from specivo_speech.registry import catalogue, installed

    cat = catalogue.load()
    for model_id in LOADED.values():
        entry = cat.require(model_id)
        target = root / model_id
        files = []
        for pinned in installed.pins(entry):
            path = target / pinned["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake weights")
            files.append({"path": pinned["path"], "size": 12, "sha256": "0" * 64})
        manifest = {"manifest_version": 1, "id": model_id, "source_files": installed.pins(entry), "files": files}
        (target / installed.MANIFEST).write_text(json.dumps(manifest))


def _loads() -> dict[str, Any]:
    from specivo_speech.engines.align import Wav2Vec2Aligner
    from specivo_speech.engines.diarize import PyannoteDiarizer
    from specivo_speech.engines.gigaam_asr import GigaAMRecognizer
    from specivo_speech.engines.silero import SileroVad
    from specivo_speech.engines.whisper import WhisperRecognizer
    from specivo_speech.registry import catalogue

    cat = catalogue.load()

    def aligner(language: str) -> Any:
        adapter = Wav2Vec2Aligner()
        adapter.use({language: cat.require(LOADED[f"aligner-{language}"])})
        return adapter._for(language)

    return {
        "silero": lambda: SileroVad().load(),
        "punkt": lambda: models_dir.ensure_punkt(download=True),  # what `models install` of an aligner does
        "whisper": lambda: WhisperRecognizer().load(cat.require(LOADED["whisper"]), "cpu", "int8"),
        "gigaam": lambda: GigaAMRecognizer().load(cat.require(LOADED["gigaam"]), "cpu"),
        "aligner-en": lambda: aligner("en"),
        "aligner-th": lambda: aligner("th"),
        "pyannote": lambda: PyannoteDiarizer().load(cat.require(LOADED["pyannote"]), "cpu"),
    }


def main() -> int:
    root = models_dir.prepare(writable=True)  # before any ML import, as the processes do
    _fake_install(root)
    _patch_downloads()
    outcomes: dict[str, str] = {}
    for name, load in _loads().items():
        current[0] = name
        try:
            load()
            outcomes[name] = "loaded"
        except Fetched:
            outcomes[name] = "fetched"
        except Exception as exc:
            # A library that catches the fake's stop and raises its own error.
            outcomes[name] = f"{type(exc).__name__}: {exc}"[:300]
    print(json.dumps({"models_dir": str(root), "resolved": _resolved(), "written": written, "outcomes": outcomes}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

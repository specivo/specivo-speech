"""Engine adapter interface: load a model, transcribe, free memory."""

from __future__ import annotations

import logging
from pathlib import Path

from specivo_speech.registry.model_registry import ModelSpec

log = logging.getLogger("daemon.engines")


def _free_memory() -> None:
    """Best-effort GPU/MPS memory release after unloading a model."""
    try:
        import gc

        import torch

        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        mps = getattr(torch.backends, "mps", None)
        if mps is not None and mps.is_available():
            torch.mps.empty_cache()
    except Exception as exc:  # torch may be absent in some contexts
        log.debug("memory release skipped: %s", exc)


def trim_process_memory() -> None:
    """Hand freed heap memory back to the operating system (best effort).

    After a model is dropped, glibc keeps much of the freed memory in its arenas, so
    the container's resident size barely moves; ``malloc_trim(0)`` returns it. Only on
    Linux with glibc; elsewhere (macOS, musl) this does nothing.
    """
    import gc
    import sys

    gc.collect()
    if not sys.platform.startswith("linux"):
        return
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError) as exc:
        log.debug("malloc_trim unavailable: %s", exc)


class Engine:
    def load(
        self, spec: ModelSpec, device: str, compute_type: str, hf_token: str | None, diarize_device: str | None = None
    ) -> None:
        raise NotImplementedError

    def unload(self) -> None:
        raise NotImplementedError

    def transcribe(self, filepath: Path, language: str, diarize_method: str) -> dict:
        raise NotImplementedError

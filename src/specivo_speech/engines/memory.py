"""Giving model memory back after an adapter unloads its model."""

from __future__ import annotations

import logging

log = logging.getLogger("daemon.engines")


def free_device_memory() -> None:
    """Best-effort GPU/MPS cache release after a model was dropped."""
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


def is_out_of_memory(exc: BaseException) -> bool:
    """A library's "out of memory" error (torch and CTranslate2 raise RuntimeError)."""
    text = str(exc).lower()
    return "out of memory" in text or "cuda error: out of memory" in text

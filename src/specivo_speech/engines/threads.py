"""Torch thread limits for the whole process.

``TORCH_NUM_THREADS`` is applied once, when the worker starts and before any model
loads, so every torch model (GigaAM, the aligners, pyannote) uses at most that many
threads, as the container's CPU allowance says. Torch sizes its pools from the host's
cores otherwise, and a container limited to two CPUs would run dozens of threads. The
Whisper engine has its own setting (``WHISPER_THREADS``): CTranslate2 is not torch.
"""

from __future__ import annotations

import importlib.util
import logging

log = logging.getLogger("daemon.engines")


def apply_torch_threads(threads: int | None) -> int | None:
    """Limit torch's intra-op and inter-op threads to ``threads``. None or 0 leaves
    torch's default (each engine may still set its own: GigaAM defaults to 2); a process
    without torch is left alone. Returns the limit applied, or None."""
    if not threads or threads < 0 or importlib.util.find_spec("torch") is None:
        return None
    import torch

    torch.set_num_threads(threads)
    try:
        torch.set_num_interop_threads(threads)
    except RuntimeError:
        # Torch allows it once, before parallel work has started; keep the first value.
        log.warning(
            "Torch inter-op threads were already set (%d); TORCH_NUM_THREADS limits the others",
            torch.get_num_interop_threads(),
        )
    log.info("Torch threads limited to %d (TORCH_NUM_THREADS)", threads)
    return threads

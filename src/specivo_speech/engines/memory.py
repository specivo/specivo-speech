"""Model memory: giving it back after an adapter unloads its model, and how much a
worker may use (the container's limit or the machine's memory; a CUDA card's)."""

from __future__ import annotations

import logging
import os
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.stages.errors import ResourceExhausted

log = logging.getLogger("daemon.engines")


def free_device_memory() -> None:
    """Best-effort GPU/MPS cache release after a model was dropped."""
    import gc
    import sys

    gc.collect()
    torch = sys.modules.get("torch")
    if torch is None:
        return  # no model of this process uses torch: nothing to release
    try:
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
    return "out of memory" in str(exc).lower()


@contextmanager
def out_of_memory_as_exhausted(what: str, batch_size: int | None = None) -> Generator[None]:
    """Turn a library's out-of-memory error inside the block into ``ResourceExhausted``
    (retried in place with a smaller batch, or on another device); any other error
    passes through. ``batch_size``: the batch the block decodes, which the retry halves."""
    try:
        yield
    except RuntimeError as exc:
        if is_out_of_memory(exc):
            raise ResourceExhausted(f"out of device memory while {what}", batch_size=batch_size) from exc
        raise


# cgroup files that hold a container's memory limit (v2, then v1).
CGROUP_LIMIT_FILES = (
    Path("/sys/fs/cgroup/memory.max"),
    Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
)
_MB = 1024 * 1024


@dataclass(frozen=True)
class MemoryLimit:
    """The memory this process may use, in MB, and where that figure came from."""

    mb: int
    source: str  # "cgroup" (the container's limit) or "host" (the machine's memory)


def host_memory_mb() -> int | None:
    """The machine's physical memory (Linux and macOS), or None when unknown."""
    try:
        return int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // _MB)
    except (ValueError, OSError, AttributeError):
        return None


def _cgroup_limit_mb(files: Sequence[Path]) -> int | None:
    for file in files:
        try:
            text = file.read_text().strip()
        except OSError:
            continue
        if text.isdigit():
            return int(text) // _MB
    return None  # no file, or "max" (no limit)


def memory_limit(files: Sequence[Path] = CGROUP_LIMIT_FILES, host_mb: int | None = None) -> MemoryLimit | None:
    """The container's memory limit when one is set and below the machine's memory,
    else the machine's memory. cgroup v1 reports "no limit" as a huge number, which the
    comparison with the machine's memory filters out."""
    host = host_mb if host_mb is not None else host_memory_mb()
    limit = _cgroup_limit_mb(files)
    if limit is not None and (host is None or limit < host):
        return MemoryLimit(limit, "cgroup")
    return MemoryLimit(host, "host") if host is not None else None


def gpu_memory_mb(device: str) -> int | None:
    """The total memory of a CUDA card (``cuda`` or ``cuda:N``), or None when unknown."""
    try:
        import torch

        if not torch.cuda.is_available():
            return None
        index = int(device.split(":", 1)[1]) if ":" in device else 0
        return int(torch.cuda.get_device_properties(index).total_memory // _MB)
    except Exception as exc:
        log.debug("GPU memory unknown: %s", exc)
        return None

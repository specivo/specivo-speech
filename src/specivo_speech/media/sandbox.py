"""The sandbox of the media tools, as the processes that start them see it.

``MEDIA_SANDBOX`` says what the launcher (``media/launcher.py``) must do on Linux:

- ``required`` (the default on Linux): every tool runs under Landlock; a process that
  runs tools refuses to start when the kernel has no Landlock (``check``).
- ``best_effort``: Landlock when the kernel has it; a warning at start when not.
- ``off``: limits only (the default elsewhere: macOS has no Landlock; development only).

``harden_process`` makes the daemon and the realtime worker non-dumpable: a process of
the same user (a tool a hostile file took over, were it to escape its sandbox) can
neither read their memory and environment through ``/proc`` nor attach to them.
"""

from __future__ import annotations

import ctypes
import logging
import sys

from specivo_speech.media import launcher, runner

log = logging.getLogger("media.sandbox")

MODES = ("required", "best_effort", "off")
_PR_SET_DUMPABLE = 4


class SandboxUnavailable(RuntimeError):
    """``MEDIA_SANDBOX=required`` on a system without Landlock."""


def default_mode() -> str:
    return "required" if sys.platform.startswith("linux") else "off"


def check(mode: str) -> int:
    """Check ``mode`` against the kernel and make it the runner's; the Landlock ABI
    version (0: none). Raises ``SandboxUnavailable`` for ``required`` without one."""
    if mode not in MODES:
        raise ValueError(f"MEDIA_SANDBOX must be one of {', '.join(MODES)}")
    abi = launcher.landlock_abi()
    if mode == "required" and abi < 1:
        raise SandboxUnavailable(
            "MEDIA_SANDBOX=required, but this kernel offers no Landlock (Linux 5.13 or later, "
            "enabled in the LSM list, and allowed by the container's seccomp profile). "
            "Set MEDIA_SANDBOX=best_effort to run the media tools without it."
        )
    if mode == "best_effort" and abi < 1:
        log.warning("MEDIA_SANDBOX=best_effort: no Landlock on this kernel; media tools run with limits only")
    elif mode != "off":
        log.info("Media tools run under Landlock (ABI %d)", abi)
    runner.configure(mode)
    return abi


def harden_process() -> None:
    """No core dumps, no ``/proc/<pid>/environ`` or memory for other processes, no
    ptrace attach (Linux; nothing elsewhere)."""
    if not sys.platform.startswith("linux"):
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_DUMPABLE")

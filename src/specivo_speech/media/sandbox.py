"""The sandbox of the media tools, as the processes that start them see it.

``MEDIA_SANDBOX`` says what the launcher (``media/launcher.py``) must do on Linux:

- ``required`` (the default on Linux): every tool runs under Landlock with its file
  system and network rules; a process that runs tools refuses to start when the
  kernel's Landlock ABI is below 4 (Linux 6.7), and warns when it is below 6 (no
  signal and abstract-socket scoping) (``check``).
- ``best_effort``: what the kernel offers; a warning at start naming each missing
  protection.
- ``off``: limits only (the default elsewhere: macOS has no Landlock; development only).

``harden_process`` makes the daemon and the realtime worker non-dumpable: a process of
the same user (a tool a hostile file took over, were it to escape its sandbox) can
neither read their memory and environment through ``/proc`` nor attach to them. A
process that runs tools is also a child subreaper: whatever a tool started and left
behind becomes its child, and ``runner.sweep_orphans`` kills it after the run.
"""

from __future__ import annotations

import ctypes
import logging
import sys

from specivo_speech.media import launcher, runner

log = logging.getLogger("media.sandbox")

MODES = ("required", "best_effort", "off")
_PR_SET_DUMPABLE = 4
_PR_SET_CHILD_SUBREAPER = 36


class SandboxUnavailable(RuntimeError):
    """``MEDIA_SANDBOX=required`` on a system without Landlock."""


def default_mode() -> str:
    return "required" if sys.platform.startswith("linux") else "off"


# Landlock ABI versions: 1 the file system (Linux 5.13), 4 TCP bind/connect (Linux 6.7),
# 6 signal and abstract Unix socket scoping (Linux 6.12).
MIN_REQUIRED_ABI = launcher.NETWORK_ABI
_PROTECTIONS = (
    (1, "file system rules (Landlock ABI 1, Linux 5.13)"),
    (launcher.NETWORK_ABI, "no TCP bind or connect (Landlock ABI 4, Linux 6.7)"),
    (
        launcher.SCOPE_ABI,
        "signal and abstract Unix socket scoping (Landlock ABI 6, Linux 6.12): a tool can send signals "
        "to the daemon and to every other process of its user",
    ),
)


def missing(abi: int) -> list[str]:
    """The protections a kernel with Landlock ABI ``abi`` cannot give."""
    return [name for needed, name in _PROTECTIONS if abi < needed]


def check(mode: str) -> int:
    """Check ``mode`` against the kernel and make it the runner's; the Landlock ABI
    version (0: none). ``required`` needs ABI 4 (file system and network rules) and
    raises ``SandboxUnavailable`` below it; a kernel without ABI 6 is a warning.
    ``best_effort`` warns about every missing protection."""
    if mode not in MODES:
        raise ValueError(f"MEDIA_SANDBOX must be one of {', '.join(MODES)}")
    abi = launcher.landlock_abi()
    gaps = missing(abi)
    if mode == "required" and abi < MIN_REQUIRED_ABI:
        raise SandboxUnavailable(
            f"MEDIA_SANDBOX=required needs Landlock ABI {MIN_REQUIRED_ABI} or later (Linux 6.7+: file "
            f"system and network rules), but this kernel offers ABI {abi} "
            f"({'no Landlock' if abi < 1 else 'missing: ' + '; '.join(gaps)}). Landlock must be enabled in "
            "the kernel's LSM list and allowed by the container's seccomp profile. "
            "Set MEDIA_SANDBOX=best_effort to run the media tools with what this kernel offers."
        )
    if mode != "off" and gaps:
        log.warning("MEDIA_SANDBOX=%s with Landlock ABI %d: media tools run without %s", mode, abi, "; ".join(gaps))
    if mode != "off" and abi >= 1:
        log.info("Media tools run under Landlock (ABI %d)", abi)
    runner.configure(mode)
    return abi


def harden_process(*, runs_tools: bool = True) -> None:
    """No core dumps, no ``/proc/<pid>/environ`` or memory for other processes, no
    ptrace attach; with ``runs_tools``, a child subreaper (Linux; nothing elsewhere)."""
    if not sys.platform.startswith("linux"):
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_DUMPABLE")
    if runs_tools and libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER")

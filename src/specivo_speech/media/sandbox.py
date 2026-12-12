"""The sandbox of the media tools, as the processes that start them see it.

``MEDIA_SANDBOX`` says what the launcher (``media/launcher.py``) must do on Linux:

- ``required`` (the default on Linux): every tool runs under Landlock with its file
  system and network rules and under the launcher's seccomp filter (no socket, no new
  process); a process that runs tools refuses to start when the kernel's Landlock ABI
  is below 4 (Linux 6.7) or the filter cannot be installed (``self_test``), and warns
  when the ABI is below 6 (no signal and abstract-socket scoping) (``check``).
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
import json
import logging
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.core.error_text import OwnMessage
from specivo_speech.media import launcher, runner

log = logging.getLogger("media.sandbox")

MODES = ("required", "best_effort", "off")
# What ``off`` means to somebody who runs the service on a computer of their own.
OFF_WARNING = (
    "Media tools run without a sandbox (MEDIA_SANDBOX=off; only Linux has one): ffmpeg reads every file with "
    "the rights of your account. Transcribe only files you trust, and keep ffmpeg up to date"
)
_PR_SET_DUMPABLE = 4
_PR_SET_CHILD_SUBREAPER = 36


class SandboxUnavailable(OwnMessage, RuntimeError):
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
    if mode != "off" and sys.platform.startswith("linux"):
        _check_seccomp(mode)
    runner.configure(mode)
    return abi


@dataclass(frozen=True)
class SelfTest:
    """What ``launcher --self-test`` reported: ``ok`` when the sandbox was set up and the
    seccomp filter refused a socket and a fork; ``detail`` says why not."""

    ok: bool
    detail: str
    landlock_abi: int = 0


def self_test(timeout: float = 20.0) -> SelfTest:
    """Run the launcher's self-test in a child process (Linux; the caller stays unrestricted)."""
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-S", str(Path(launcher.__file__)), launcher.SELF_TEST],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return SelfTest(False, f"the self-test did not run: {type(exc).__name__}")
    try:
        report = json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return SelfTest(False, f"the self-test exited {done.returncode} without a report")
    abi = int(report.get("landlock_abi") or 0)
    if done.returncode == 0:
        return SelfTest(True, f"seccomp filter ({report.get('seccomp_arch')}) refuses sockets and fork", abi)
    if done.returncode == launcher.SETUP_FAILED:
        return SelfTest(False, f"the sandbox could not be set up: {str(report.get('error', ''))[:200]}", abi)
    return SelfTest(False, "the seccomp filter let a socket or a fork through", abi)


def _check_seccomp(mode: str) -> None:
    result = self_test()
    if result.ok:
        log.info("Media tools run under a seccomp filter")
        return
    if mode == "required":
        raise SandboxUnavailable(
            f"MEDIA_SANDBOX=required needs the media tools' seccomp filter, but {result.detail}. The "
            "container's seccomp profile must allow seccomp(2)/prctl(PR_SET_SECCOMP) (Docker's default does). "
            "Set MEDIA_SANDBOX=best_effort to run the media tools without it."
        )
    log.warning("MEDIA_SANDBOX=%s: media tools run without the seccomp filter (%s)", mode, result.detail)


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

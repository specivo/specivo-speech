"""The launcher between the runner and the tool: limits, then the sandbox, then ``exec``.

Run as ``python -I -S launcher.py <config json> <tool> <args...>`` by ``runner`` (never
imported by the service): a fresh, single-threaded interpreter, so nothing here can
deadlock on a lock another thread of the daemon held at ``fork`` (the reason this is
not a ``preexec_fn``). Standard library only.

In order:

1. **Linux:** ``PR_SET_PDEATHSIG`` (SIGKILL when the spawning thread dies), then the
   parent pid must still be the runner's (it may have died before the call).
2. **Limits** (``setrlimit``): address space, CPU time (soft; the hard limit one second
   later), file size, no core dumps. A value above the current hard limit is clamped
   to it, never skipped.
3. **Landlock** (Linux 5.13+, ``sandbox`` ``required`` or ``best_effort``): the tool may
   execute and read the system's program and library directories, read the dynamic
   linker's cache, and touch the files of this one call (``grants``): read its input,
   write and truncate the output file the runner created for it (``readwrite``: and
   read it back, for the M4A muxer's ``+faststart``). Nothing else on the
   file system: it creates, renames and removes no file, not even in its job
   directory (no ``/proc`` of other processes, no blob store, no secrets). From ABI 4
   it may neither bind nor connect TCP sockets; from ABI 6 it cannot signal processes
   outside its sandbox or reach abstract Unix sockets. ``PR_SET_NO_NEW_PRIVS`` first.
   Not blocked by Landlock: UDP, Unix sockets with a path, netlink (the deployment
   mounts no socket into a container that runs tools; the compose files say so).
4. ``exec`` the tool.

Any failure of steps 1 to 3 on Linux ends the launcher with exit code 125 and a line
on standard error that starts with ``MARKER`` followed by the run's random ``token``
from the config (the tool never sees it, so it cannot fake the line): also
``required`` on a kernel whose
Landlock ABI is below 4 (no network rules). ``best_effort`` applies what the kernel
offers. Elsewhere (macOS, for development) only the limits apply, as far as
the system honours them.
"""

from __future__ import annotations

import ctypes
import json
import os
import resource
import sys

MARKER = "specivo-launcher:"
SETUP_FAILED = 125

_LINUX = sys.platform.startswith("linux")

# prctl options
_PR_SET_PDEATHSIG = 1
_PR_SET_NO_NEW_PRIVS = 38

# Landlock (include/uapi/linux/landlock.h); the syscall numbers are the same on every
# architecture.
_SYS_CREATE_RULESET, _SYS_ADD_RULE, _SYS_RESTRICT_SELF = 444, 445, 446
_CREATE_RULESET_VERSION = 1
_RULE_PATH_BENEATH = 1
_EXECUTE, _WRITE_FILE, _READ_FILE, _READ_DIR = 1 << 0, 1 << 1, 1 << 2, 1 << 3
_REMOVE_DIR, _REMOVE_FILE, _MAKE_REG = 1 << 4, 1 << 5, 1 << 8
_REFER, _TRUNCATE, _IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
_FILE_RIGHTS = _EXECUTE | _WRITE_FILE | _READ_FILE | _TRUNCATE | _IOCTL_DEV
_NET_BIND_TCP, _NET_CONNECT_TCP = 1 << 0, 1 << 1
_SCOPE_ABSTRACT_UNIX_SOCKET, _SCOPE_SIGNAL = 1 << 0, 1 << 1

# What the tool may touch besides its job directory.
_SYSTEM_EXEC_DIRS = ("/usr", "/lib", "/lib64", "/lib32", "/bin")
_SYSTEM_READ_FILES = ("/etc/ld.so.cache", "/etc/localtime", "/dev/null", "/dev/urandom")
# The rights a call grants on its own files: read its input, write and truncate an
# output the runner created (never create, rename or remove a file); ``readwrite`` also
# reads that output back (the MP4 muxer's ``+faststart`` pass over its own output).
_GRANTS = {
    "read": _READ_FILE | _READ_DIR,
    "write": _WRITE_FILE | _TRUNCATE,
    "readwrite": _READ_FILE | _WRITE_FILE | _TRUNCATE,
}


# The ABI versions that add TCP rules and scoping. ``required`` needs NETWORK_ABI.
NETWORK_ABI = 4
SCOPE_ABI = 6


class SetupError(Exception):
    pass


class _RulesetAttr(ctypes.Structure):
    _fields_ = (
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
        ("scoped", ctypes.c_uint64),
    )


class _PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = (("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32))


def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    libc.prctl.restype = ctypes.c_int
    return libc


def _check(result: int, what: str) -> int:
    if result < 0:
        errno = ctypes.get_errno()
        raise SetupError(f"{what}: {os.strerror(errno)} (errno {errno})")
    return result


def landlock_abi(libc: ctypes.CDLL | None = None) -> int:
    """The kernel's Landlock ABI version; 0 when there is none (or it is disabled)."""
    if not _LINUX:
        return 0
    libc = libc or _libc()
    abi = libc.syscall(ctypes.c_long(_SYS_CREATE_RULESET), None, ctypes.c_size_t(0), ctypes.c_uint32(1))
    return max(int(abi), 0)


def _fs_rights(abi: int) -> int:
    rights = (1 << 13) - 1  # ABI 1: execute .. make_sym
    if abi >= 2:
        rights |= _REFER
    if abi >= 3:
        rights |= _TRUNCATE
    if abi >= 5:
        rights |= _IOCTL_DEV
    return rights


def _attr_size(abi: int) -> int:
    return 8 if abi < 4 else 16 if abi < 6 else 24


def _add_rule(libc: ctypes.CDLL, ruleset: int, target: str, access: int) -> None:
    try:
        fd = os.open(target, getattr(os, "O_PATH", 0) | os.O_CLOEXEC)
    except FileNotFoundError:
        return  # not on this system (``/lib64`` on arm64, ...)
    try:
        if not os.path.isdir(target):
            access &= _FILE_RIGHTS
        attr = _PathBeneathAttr(allowed_access=access, parent_fd=fd)
        _check(
            libc.syscall(
                ctypes.c_long(_SYS_ADD_RULE),
                ctypes.c_int(ruleset),
                ctypes.c_int(_RULE_PATH_BENEATH),
                ctypes.byref(attr),
                ctypes.c_uint32(0),
            ),
            f"landlock_add_rule {target}",
        )
    finally:
        os.close(fd)


def apply_landlock(libc: ctypes.CDLL, abi: int, exec_dirs: list[str], grants: list[list[str]]) -> None:
    """Restrict this process (and the tool it becomes) as the module docstring says.
    ``grants``: ``[path, "read" | "write" | "readwrite"]`` pairs, the files of this one call."""
    if any(right not in _GRANTS for _, right in grants):
        raise SetupError("unknown grant")
    handled = _fs_rights(abi)
    attr = _RulesetAttr(
        handled_access_fs=handled,
        handled_access_net=_NET_BIND_TCP | _NET_CONNECT_TCP if abi >= NETWORK_ABI else 0,
        scoped=_SCOPE_ABSTRACT_UNIX_SOCKET | _SCOPE_SIGNAL if abi >= SCOPE_ABI else 0,
    )
    ruleset = _check(
        libc.syscall(
            ctypes.c_long(_SYS_CREATE_RULESET), ctypes.byref(attr), ctypes.c_size_t(_attr_size(abi)), ctypes.c_uint32(0)
        ),
        "landlock_create_ruleset",
    )
    try:
        for target in exec_dirs:
            _add_rule(libc, ruleset, target, (_EXECUTE | _READ_FILE | _READ_DIR) & handled)
        for target in _SYSTEM_READ_FILES:
            _add_rule(libc, ruleset, target, _READ_FILE & handled)
        for target, right in grants:
            _add_rule(libc, ruleset, target, _GRANTS[right] & handled)
        _check(libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "PR_SET_NO_NEW_PRIVS")
        _check(
            libc.syscall(ctypes.c_long(_SYS_RESTRICT_SELF), ctypes.c_int(ruleset), ctypes.c_uint32(0)),
            "landlock_restrict_self",
        )
    finally:
        os.close(ruleset)


def _set_limits(limits: dict[str, int]) -> None:
    wanted = (
        (resource.RLIMIT_AS, limits.get("memory", -1), 0),
        (resource.RLIMIT_CPU, limits.get("cpu", -1), 1),
        (resource.RLIMIT_FSIZE, limits.get("fsize", -1), 0),
        (resource.RLIMIT_CORE, 0, 0),
    )
    for res, value, extra in wanted:
        if value < 0:
            continue
        _, hard = resource.getrlimit(res)
        cap = hard if hard != resource.RLIM_INFINITY else None
        soft = value if cap is None else min(value, cap)
        new_hard = soft + extra if cap is None else min(soft + extra, cap)
        try:
            resource.setrlimit(res, (soft, new_hard))
        except (ValueError, OSError) as exc:
            if _LINUX:
                raise SetupError(f"setrlimit {res}: {exc}") from exc
            # macOS refuses an address-space limit; development only.


def _linux_setup(config: dict) -> None:
    libc = _libc()
    _check(libc.prctl(_PR_SET_PDEATHSIG, 9, 0, 0, 0), "PR_SET_PDEATHSIG")
    if os.getppid() != config["ppid"]:
        raise SetupError("the runner is gone")
    _set_limits(config["limits"])
    mode = config["sandbox"]
    if mode == "off":
        return
    abi = landlock_abi(libc)
    if mode == "required" and abi < NETWORK_ABI:
        raise SetupError("Landlock is not available" if abi < 1 else f"Landlock ABI {abi} has no network rules")
    if abi < 1:
        return
    apply_landlock(libc, abi, config["exec_dirs"], config["grants"])


def main(argv: list[str]) -> None:
    config = json.loads(argv[1])
    program = argv[2:]
    try:
        if _LINUX:
            _linux_setup(config)
        else:
            _set_limits(config["limits"])
    except Exception as exc:  # anything at all: never run the tool half set up
        sys.stderr.write(f"{MARKER}{config.get('token', '')} {exc}\n")
        sys.stderr.flush()
        os._exit(SETUP_FAILED)
    os.execv(program[0], program)


if __name__ == "__main__":
    main(sys.argv)

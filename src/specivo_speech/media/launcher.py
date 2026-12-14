"""The launcher between the runner and the tool: limits, then the sandbox, then ``exec``.

Run as ``python -I -S launcher.py <config json> <tool> <args...>`` by ``runner`` (never
imported by the service): a fresh, single-threaded interpreter, so nothing here can
deadlock on a lock another thread of the daemon held at ``fork`` (the reason this is
not a ``preexec_fn``). Standard library only.

In order:

1. **Linux:** ``PR_SET_PDEATHSIG`` (SIGKILL when the spawning thread dies), then the
   parent pid must still be the runner's (it may have died before the call).
2. **Limits** (``setrlimit``): address space, CPU time (soft; the hard limit one second
   later), file size, the stack of a thread (``_STACK_BYTES``), no core dumps. A value above
   the current hard limit is clamped to it, never skipped.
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
4. **seccomp** (``required`` or ``best_effort``): a filter that refuses ``socket`` and
   ``socketpair`` (closing UDP, Unix sockets with a path and netlink), every new process
   (``clone`` only with ``CLONE_THREAD``, ``clone3`` answers ENOSYS so glibc falls back to
   ``clone``, no ``fork``/``vfork``), and ptrace, io_uring, namespaces, mounts, ``bpf``,
   keyrings and the like; a call of another architecture kills the tool
   (``seccomp_program``). ``required`` fails when it cannot be installed.
5. ``exec`` the tool.

Any failure of steps 1 to 4 on Linux ends the launcher with exit code 125 and a line
on standard error that starts with ``MARKER`` followed by the run's random ``token``
from the config (the tool never sees it, so it cannot fake the line): also
``required`` on a kernel whose
Landlock ABI is below 4 (no network rules). ``best_effort`` applies what the kernel
offers. Elsewhere (macOS, for development) only the limits apply, as far as
the system honours them.
"""

from __future__ import annotations

import ctypes
import functools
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


# -- seccomp ------------------------------------------------------------------------------------
#
# A classic BPF program (``struct sock_filter[]``) installed with ``prctl(PR_SET_SECCOMP,
# SECCOMP_MODE_FILTER)`` right before ``exec``: a file decode needs no socket and no new
# process. Standard library only (no libseccomp binding is maintained under a permissive
# licence). Stacks on the container runtime's own filter, which it can only narrow.

_PR_SET_SECCOMP = 22
_SECCOMP_MODE_FILTER = 2
_RET_KILL_PROCESS = 0x80000000
_RET_ERRNO = 0x00050000
_RET_ALLOW = 0x7FFF0000
_EPERM, _EACCES, _ENOSYS = 1, 13, 38
# clone(2) flags of a new thread as glibc and musl make them (pthread_create); any other
# bit (a new process, namespaces, a signal on exit, CLONE_PARENT, ...) is refused.
_CLONE_THREAD = 0x00010000
_THREAD_FLAGS = (
    0x00000100  # CLONE_VM
    | 0x00000200  # CLONE_FS
    | 0x00000400  # CLONE_FILES
    | 0x00000800  # CLONE_SIGHAND
    | 0x00040000  # CLONE_SYSVSEM
    | 0x00080000  # CLONE_SETTLS
    | 0x00100000  # CLONE_PARENT_SETTID
    | 0x00200000  # CLONE_CHILD_CLEARTID
    | _CLONE_THREAD
)
_PERSONALITY_QUERY = 0xFFFFFFFF
# BPF opcodes: BPF_LD|BPF_W|BPF_ABS, BPF_JMP|BPF_JEQ|BPF_K, BPF_JMP|BPF_JGE|BPF_K,
# BPF_JMP|BPF_JSET|BPF_K, BPF_RET|BPF_K.
_LD_ABS, _JEQ, _JGE, _JSET, _RET = 0x20, 0x15, 0x35, 0x45, 0x06
# struct seccomp_data: int nr; __u32 arch; __u64 instruction_pointer; __u64 args[6]
# (little endian on both architectures: the low half of args[0] is at offset 16). The
# arguments checked here are ints (pid_t, flags, persona), so the low half is the value.
_OFF_NR, _OFF_ARCH, _OFF_ARG0_LOW, _OFF_ARG1_LOW = 0, 4, 16, 24
# fcntl commands that make the kernel signal another process: F_SETOWN, F_SETSIG,
# F_SETOWN_EX (with O_ASYNC on a pipe the parent reads).
_FCNTL_SIGNAL_CMDS = (8, 10, 15)
_X32_SYSCALL_BIT = 0x40000000


# Syscall numbers (x86_64, aarch64; None: not on that architecture), from
# arch/x86/entry/syscalls/syscall_64.tbl and include/uapi/asm-generic/unistd.h.
_NR: dict[str, tuple[int | None, int | None]] = {
    "socket": (41, 198),
    "socketpair": (53, 199),
    "clone": (56, 220),
    "clone3": (435, 435),
    "io_uring_setup": (425, 425),
    "io_uring_enter": (426, 426),
    "io_uring_register": (427, 427),
    "kill": (62, 129),
    "tgkill": (234, 131),
    "rt_sigqueueinfo": (129, 138),
    "rt_tgsigqueueinfo": (297, 240),
    "fcntl": (72, 25),
    "prlimit64": (302, 261),
    "personality": (135, 92),
    # Denied (EPERM) from here on.
    "fork": (57, None),
    "vfork": (58, None),
    "ptrace": (101, 117),
    "process_vm_readv": (310, 270),
    "process_vm_writev": (311, 271),
    "tkill": (200, 130),
    "pidfd_send_signal": (424, 424),
    "pidfd_open": (434, 434),
    "pidfd_getfd": (438, 438),
    "process_madvise": (440, 440),
    "kcmp": (312, 272),
    "setpriority": (141, 140),
    "sched_setparam": (142, 118),
    "sched_setscheduler": (144, 119),
    "sched_setaffinity": (203, 122),
    "sched_setattr": (314, 274),
    "ioprio_set": (251, 30),
    "migrate_pages": (256, 238),
    "move_pages": (279, 239),
    "unshare": (272, 97),
    "setns": (308, 268),
    "mount": (165, 40),
    "umount2": (166, 39),
    "pivot_root": (155, 41),
    "chroot": (161, 51),
    "open_tree": (428, 428),
    "move_mount": (429, 429),
    "fsopen": (430, 430),
    "fsconfig": (431, 431),
    "fsmount": (432, 432),
    "fspick": (433, 433),
    "mount_setattr": (442, 442),
    "bpf": (321, 280),
    "perf_event_open": (298, 241),
    "userfaultfd": (323, 282),
    "add_key": (248, 217),
    "request_key": (249, 218),
    "keyctl": (250, 219),
    "init_module": (175, 105),
    "finit_module": (313, 273),
    "delete_module": (176, 106),
    "kexec_load": (246, 104),
    "kexec_file_load": (320, 294),
    "open_by_handle_at": (304, 265),
    "memfd_create": (319, 279),
    "memfd_secret": (447, 447),
}
# Refused with EACCES: the way to UDP, Unix sockets with a path and netlink (Landlock
# covers TCP and the file system only).
SOCKET_CALLS = ("socket", "socketpair")
# Refused with ENOSYS: callers fall back (glibc from clone3 to clone, which is checked).
ENOSYS_CALLS = ("clone3", "io_uring_setup", "io_uring_enter", "io_uring_register")
# Refused with EPERM: new processes, other processes (signals, memory, priorities,
# scheduling, page migration), namespaces and mounts, kernel facilities no decoder needs
# (bpf, perf events, userfaultfd, keyrings, modules, kexec, handles), and file-less
# executables (memfd). The filter does not rely on the container runtime's own profile.
DENIED_CALLS = tuple(list(_NR)[list(_NR).index("fork") :])
_ARCH_INDEX = {"x86_64": 0, "aarch64": 1}
_AUDIT_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}


def _nr(arch_name: str, name: str) -> int | None:
    return _NR[name][_ARCH_INDEX[arch_name]]


def _nr_of(arch_name: str, name: str) -> int:
    """The number of a call every supported architecture has."""
    number = _nr(arch_name, name)
    if number is None:
        raise KeyError(f"{name} has no number on {arch_name}")
    return number


class _SockFilter(ctypes.Structure):
    _fields_ = (
        ("code", ctypes.c_uint16),
        ("jt", ctypes.c_uint8),
        ("jf", ctypes.c_uint8),
        ("k", ctypes.c_uint32),
    )


class _SockFprog(ctypes.Structure):
    _fields_ = (("len", ctypes.c_ushort), ("filter", ctypes.POINTER(_SockFilter)))


Instruction = tuple[int, int, int, int]


def seccomp_arch(machine: str | None = None) -> str | None:
    """The filter's architecture name for this machine, or None when it has no table."""
    name = machine if machine is not None else os.uname().machine
    name = {"amd64": "x86_64", "arm64": "aarch64"}.get(name, name)
    return name if name in _ARCH_INDEX else None


def _one_of(nr: int, values: tuple[int, ...]) -> list[Instruction]:
    """Syscall ``nr``: allowed when the low half of its first argument is one of ``values``,
    else EPERM; any other syscall skips the block (the accumulator holds ``nr`` on entry
    and again on the way out)."""
    if nr is None:
        raise SetupError("no number for a checked syscall")
    n = len(values)
    block: list[Instruction] = [(_JEQ, 0, n + 3, nr), (_LD_ABS, 0, 0, _OFF_ARG0_LOW)]
    block += [(_JEQ, n - i, 0, value) for i, value in enumerate(values)]
    block += [(_RET, 0, 0, _RET_ERRNO | _EPERM), (_RET, 0, 0, _RET_ALLOW)]
    return block


def _none_of(nr: int, values: tuple[int, ...]) -> list[Instruction]:
    """Syscall ``nr``: EPERM when the low half of its second argument is one of
    ``values``, else allowed; any other syscall skips the block."""
    n = len(values)
    block: list[Instruction] = [(_JEQ, 0, n + 3, nr), (_LD_ABS, 0, 0, _OFF_ARG1_LOW)]
    block += [(_JEQ, n - i, 0, value) for i, value in enumerate(values)]
    block += [(_RET, 0, 0, _RET_ALLOW), (_RET, 0, 0, _RET_ERRNO | _EPERM)]
    return block


def seccomp_program(arch_name: str, pid: int) -> list[Instruction]:
    """The filter as ``(code, jt, jf, k)`` instructions for a tool whose process id is
    ``pid`` (the launcher's: ``exec`` keeps it). In this order:

    1. the architecture must be this machine's (``AUDIT_ARCH_*``): anything else (i386
       or another compat entry) kills the process; on x86_64 an x32 number
       (``nr >= 0x40000000``) too;
    2. ``socket`` and ``socketpair``: ``EACCES``;
    3. ``clone3`` and io_uring: ``ENOSYS`` (``clone3``'s flags are in memory a filter
       cannot read; glibc falls back to ``clone``);
    4. the ``deny`` list: ``EPERM``;
    5. ``kill``, ``tgkill``, ``rt_sigqueueinfo`` and ``rt_tgsigqueueinfo`` only to
       ``pid``; ``prlimit64`` only on 0 or ``pid``; ``personality`` only 0 or the query;
       ``fcntl`` not with ``F_SETOWN``, ``F_SETSIG`` or ``F_SETOWN_EX``; else ``EPERM``;
    6. ``clone`` only with ``CLONE_THREAD`` and no flag beyond a thread's, else ``EPERM``;
    7. everything else: allowed.
    """
    nr = functools.partial(_nr, arch_name)
    nr_of = functools.partial(_nr_of, arch_name)
    prog: list[Instruction] = [
        (_LD_ABS, 0, 0, _OFF_ARCH),
        (_JEQ, 1, 0, _AUDIT_ARCH[arch_name]),
        (_RET, 0, 0, _RET_KILL_PROCESS),
        (_LD_ABS, 0, 0, _OFF_NR),
    ]
    if arch_name == "x86_64":
        prog += [(_JGE, 0, 1, _X32_SYSCALL_BIT), (_RET, 0, 0, _RET_KILL_PROCESS)]
    verdicts = [(name, _RET_ERRNO | _EACCES) for name in SOCKET_CALLS]
    verdicts += [(name, _RET_ERRNO | _ENOSYS) for name in ENOSYS_CALLS]
    verdicts += [(name, _RET_ERRNO | _EPERM) for name in DENIED_CALLS]
    for name, verdict in verdicts:
        number = nr(name)
        if number is not None:
            prog += [(_JEQ, 0, 1, number), (_RET, 0, 0, verdict)]
    prog += _one_of(nr_of("kill"), (pid,))
    prog += _one_of(nr_of("tgkill"), (pid,))
    prog += _one_of(nr_of("rt_sigqueueinfo"), (pid,))
    prog += _one_of(nr_of("rt_tgsigqueueinfo"), (pid,))
    prog += _none_of(nr_of("fcntl"), _FCNTL_SIGNAL_CMDS)
    prog += _one_of(nr_of("prlimit64"), (0, pid))
    prog += _one_of(nr_of("personality"), (0, _PERSONALITY_QUERY))
    # clone: the flags are the first argument on both architectures.
    prog += [
        (_JEQ, 0, 5, nr_of("clone")),
        (_LD_ABS, 0, 0, _OFF_ARG0_LOW),
        (_JSET, 2, 0, ~_THREAD_FLAGS & 0xFFFFFFFF),
        (_JSET, 0, 1, _CLONE_THREAD),
        (_RET, 0, 0, _RET_ALLOW),
        (_RET, 0, 0, _RET_ERRNO | _EPERM),
        (_RET, 0, 0, _RET_ALLOW),
    ]
    return prog


def install_seccomp(libc: ctypes.CDLL, arch_name: str) -> None:
    """Install the filter on this process (and the tool it becomes). Needs
    ``PR_SET_NO_NEW_PRIVS`` (set here too; it cannot be unset)."""
    program = seccomp_program(arch_name, os.getpid())
    filters = (_SockFilter * len(program))(*(_SockFilter(c, t, f, k) for c, t, f, k in program))
    fprog = _SockFprog(len(program), ctypes.cast(filters, ctypes.POINTER(_SockFilter)))
    _check(libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "PR_SET_NO_NEW_PRIVS")
    _check(libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(fprog), 0, 0), "seccomp filter")


def _apply_seccomp(libc: ctypes.CDLL, mode: str) -> None:
    arch_name = seccomp_arch()
    if arch_name is None:
        if mode == "required":
            raise SetupError(f"no seccomp filter for the machine {os.uname().machine}")
        return
    try:
        install_seccomp(libc, arch_name)
    except SetupError:
        if mode == "required":
            raise


# The stack of each thread counts in full against the address space. A machine may give 16 MB or
# more, which the tool's threads would take from the memory its work needs.
_STACK_BYTES = 8 * 1024 * 1024


def _set_limits(limits: dict[str, int]) -> None:
    wanted = (
        (resource.RLIMIT_AS, limits.get("memory", -1), 0),
        (resource.RLIMIT_CPU, limits.get("cpu", -1), 1),
        (resource.RLIMIT_FSIZE, limits.get("fsize", -1), 0),
        (resource.RLIMIT_STACK, _STACK_BYTES, 0),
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
    if abi >= 1:
        apply_landlock(libc, abi, config["exec_dirs"], config["grants"])
    _apply_seccomp(libc, mode)


SELF_TEST = "--self-test"


def self_test() -> int:
    """Set up the sandbox with no grants (Landlock where the kernel has it, whatever its
    ABI: the Landlock check is separate; the seccomp filter always), then try what the
    filter must refuse: print one JSON line and exit 0 when
    every refusal held, 1 when one did not, ``SETUP_FAILED`` when the setup failed. The
    start-up check (``media.sandbox.check``) and ``specivo-speech doctor`` run it in a
    child process, so the caller itself is never restricted."""
    import socket  # before the sandbox: Landlock then refuses reading the library

    result: dict[str, object] = {"landlock_abi": 0, "seccomp_arch": seccomp_arch()}
    libc = _libc()
    try:
        _linux_setup({"ppid": os.getppid(), "sandbox": "best_effort", "limits": {}, "exec_dirs": [], "grants": []})
        _apply_seccomp(libc, "required")  # again, strictly: the filter is what is tested
    except Exception as exc:
        result["error"] = str(exc)
        print(json.dumps(result), flush=True)
        return SETUP_FAILED
    result["landlock_abi"] = landlock_abi(libc)
    held = []
    for family, kind in ((socket.AF_UNIX, socket.SOCK_STREAM), (socket.AF_INET, socket.SOCK_DGRAM)):
        try:
            socket.socket(family, kind).close()
        except PermissionError:
            held.append(True)
        else:
            held.append(False)
    # A queued signal to the parent (signal 0: harmless should the filter let it through).
    siginfo = (ctypes.c_int * 32)(0, 0, -1)  # si_signo, si_errno, si_code = SI_QUEUE
    queued = libc.syscall(
        ctypes.c_long(_nr_of(seccomp_arch() or "x86_64", "rt_sigqueueinfo")),
        ctypes.c_int(os.getppid()),
        ctypes.c_int(0),
        siginfo,
    )
    held.append(queued == -1 and ctypes.get_errno() == _EPERM)
    # clone3 must answer ENOSYS (glibc then falls back to clone, which the filter checks).
    clone3 = ctypes.c_long(_nr_of(seccomp_arch() or "x86_64", "clone3"))
    held.append(libc.syscall(clone3, None, ctypes.c_size_t(0)) == -1 and ctypes.get_errno() == _ENOSYS)
    try:
        pid = os.fork()
    except PermissionError:
        held.append(True)
    else:
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
        held.append(False)
    result["refused"] = all(held)
    print(json.dumps(result), flush=True)
    return 0 if all(held) else 1


def main(argv: list[str]) -> None:
    if argv[1:2] == [SELF_TEST]:
        sys.stdout.flush()
        os._exit(self_test() if _LINUX else SETUP_FAILED)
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

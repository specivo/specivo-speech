"""MEDIA_SANDBOX against the kernel's Landlock ABI, with the ABI mocked (any platform)."""

from __future__ import annotations

import logging
import os
import sys
from typing import Any

import pytest

from specivo_speech.media import launcher, runner, sandbox


@pytest.fixture(autouse=True)
def _keep_runner_mode():
    yield
    runner.configure("best_effort")


@pytest.fixture(autouse=True)
def _seccomp_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The launcher's self-test passes unless a test says otherwise (it would run the real
    one on Linux)."""
    monkeypatch.setattr(sandbox, "self_test", lambda timeout=20.0: sandbox.SelfTest(True, "ok", 6))


def _abi(monkeypatch: pytest.MonkeyPatch, abi: int) -> None:
    monkeypatch.setattr(launcher, "landlock_abi", lambda libc=None: abi)


@pytest.mark.parametrize("abi", [0, 1, 3])
def test_required_refuses_a_kernel_without_network_rules(monkeypatch: pytest.MonkeyPatch, abi: int) -> None:
    _abi(monkeypatch, abi)
    with pytest.raises(sandbox.SandboxUnavailable) as info:
        sandbox.check("required")
    message = str(info.value)
    assert "needs Landlock ABI 4 or later (Linux 6.7+" in message and f"offers ABI {abi}" in message
    assert ("no Landlock" in message) == (abi == 0)
    assert "MEDIA_SANDBOX=best_effort" in message


def test_required_with_abi_4_starts_and_warns_about_scoping(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _abi(monkeypatch, 4)
    with caplog.at_level(logging.INFO, logger="media.sandbox"):
        assert sandbox.check("required") == 4
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "signal and abstract Unix socket scoping" in warnings[0]
    assert "TCP" not in warnings[0]
    assert runner._sandbox_mode == "required"


def test_required_with_abi_6_starts_without_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _abi(monkeypatch, 6)
    with caplog.at_level(logging.INFO, logger="media.sandbox"):
        assert sandbox.check("required") == 6
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert any("under Landlock (ABI 6)" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("abi", "missing"),
    [
        (0, ["file system rules", "no TCP bind or connect", "signal and abstract Unix socket scoping"]),
        (3, ["no TCP bind or connect", "signal and abstract Unix socket scoping"]),
        (4, ["signal and abstract Unix socket scoping"]),
        (6, []),
    ],
)
def test_best_effort_names_every_missing_protection(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, abi: int, missing: list[str]
) -> None:
    _abi(monkeypatch, abi)
    with caplog.at_level(logging.WARNING, logger="media.sandbox"):
        assert sandbox.check("best_effort") == abi
    warnings = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    for name in missing:
        assert name in warnings
    assert bool(warnings) == bool(missing)


def test_off_checks_nothing(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    _abi(monkeypatch, 0)
    with caplog.at_level(logging.WARNING, logger="media.sandbox"):
        assert sandbox.check("off") == 0
    assert caplog.records == []


# -- the launcher applies the same rule to every run ------------------------------------------------


class _FakeLibc:
    def prctl(self, *args: int) -> int:
        return 0


def _setup(monkeypatch: pytest.MonkeyPatch, abi: int, mode: str) -> list[int]:
    applied: list[int] = []
    _abi(monkeypatch, abi)
    monkeypatch.setattr(launcher, "_libc", _FakeLibc)
    monkeypatch.setattr(launcher, "_set_limits", lambda limits: None)
    monkeypatch.setattr(launcher, "apply_landlock", lambda libc, abi, exec_dirs, grants: applied.append(abi))
    config = {"ppid": os.getppid(), "sandbox": mode, "limits": {}, "exec_dirs": [], "grants": []}
    launcher._linux_setup(config)
    return applied


@pytest.mark.parametrize("abi", [0, 3])
def test_the_launcher_refuses_required_below_abi_4(monkeypatch: pytest.MonkeyPatch, abi: int) -> None:
    with pytest.raises(launcher.SetupError):
        _setup(monkeypatch, abi, "required")


@pytest.mark.parametrize(
    ("abi", "mode", "applied"),
    [(4, "required", [4]), (6, "required", [6]), (3, "best_effort", [3]), (0, "best_effort", [])],
)
def test_the_launcher_applies_what_the_mode_allows(
    monkeypatch: pytest.MonkeyPatch, abi: int, mode: str, applied: list[int]
) -> None:
    assert _setup(monkeypatch, abi, mode) == applied


# -- seccomp ----------------------------------------------------------------------------------------


def _failing_self_test(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sandbox, "self_test", lambda timeout=20.0: sandbox.SelfTest(False, "prctl refused", 6))


def test_required_refuses_to_start_without_the_seccomp_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    _abi(monkeypatch, 6)
    _failing_self_test(monkeypatch)
    with pytest.raises(sandbox.SandboxUnavailable) as info:
        sandbox.check("required")
    assert "seccomp filter" in str(info.value) and "prctl refused" in str(info.value)


def test_best_effort_starts_without_the_seccomp_filter_and_says_so(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _abi(monkeypatch, 6)
    _failing_self_test(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="media.sandbox"):
        assert sandbox.check("best_effort") == 6
    assert "without the seccomp filter (prctl refused)" in caplog.text


def test_the_launcher_refuses_required_on_a_machine_without_a_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "seccomp_arch", lambda machine=None: None)
    with pytest.raises(launcher.SetupError, match="no seccomp filter"):
        _setup(monkeypatch, 6, "required")
    assert _setup(monkeypatch, 6, "best_effort") == [6]


def test_the_launcher_fails_closed_when_the_filter_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    class Refusing(_FakeLibc):
        def prctl(self, *args: int) -> int:
            return -1 if args[0] == launcher._PR_SET_SECCOMP else 0

    refusing: Any = Refusing()
    monkeypatch.setattr(launcher.ctypes, "get_errno", lambda: 22)
    with pytest.raises(launcher.SetupError, match="seccomp"):
        launcher._apply_seccomp(refusing, "required")
    launcher._apply_seccomp(refusing, "best_effort")  # goes on without it


@pytest.mark.parametrize(
    ("machine", "name"),
    [("x86_64", "x86_64"), ("amd64", "x86_64"), ("aarch64", "aarch64"), ("arm64", "aarch64"), ("riscv64", None)],
)
def test_the_filter_exists_for_amd64_and_arm64_only(machine: str, name: str | None) -> None:
    assert launcher.seccomp_arch(machine) == name


def _run(program: list[tuple[int, int, int, int]], nr: int, arch: int, arg0: int = 0, arg1: int = 0) -> int:
    """A tiny classic-BPF interpreter for the instructions the filter uses."""
    data = {0: nr, 4: arch, 16: arg0 & 0xFFFFFFFF, 24: arg1 & 0xFFFFFFFF}
    acc, pc = 0, 0
    while True:
        code, jt, jf, k = program[pc]
        if code == launcher._LD_ABS:
            acc, pc = data[k], pc + 1
        elif code == launcher._RET:
            return k
        else:
            hit = {launcher._JEQ: acc == k, launcher._JGE: acc >= k, launcher._JSET: bool(acc & k)}[code]
            pc += 1 + (jt if hit else jf)


ERR = launcher._RET_ERRNO
ALLOW, KILL = launcher._RET_ALLOW, launcher._RET_KILL_PROCESS
PID = 4321
THREAD = 0x003D0F00  # glibc's pthread_create flags


def _verdict(arch_name: str, name: str, arg0: int = 0, arg1: int = 0) -> int:
    program = launcher.seccomp_program(arch_name, PID)
    nr = launcher._NR[name][launcher._ARCH_INDEX[arch_name]]
    assert nr is not None
    return _run(program, nr, launcher._AUDIT_ARCH[arch_name], arg0, arg1)


@pytest.mark.parametrize("arch_name", ["x86_64", "aarch64"])
@pytest.mark.parametrize(
    ("name", "arg0", "verdict"),
    [
        ("socket", 1, ERR | 13),  # EACCES
        ("socketpair", 1, ERR | 13),
        ("clone", THREAD, ALLOW),  # a thread
        ("clone", 0x11, ERR | 1),  # a process (SIGCHLD): EPERM
        ("clone", THREAD | 0x10000000, ERR | 1),  # a thread in a new user namespace
        ("clone", THREAD | 0x00008000, ERR | 1),  # CLONE_PARENT
        ("clone", 0x00000100, ERR | 1),  # CLONE_VM alone: no CLONE_THREAD
        ("clone3", 0, ERR | 38),  # ENOSYS
        ("io_uring_setup", 0, ERR | 38),
        ("ptrace", 0, ERR | 1),
        ("unshare", 0, ERR | 1),
        ("memfd_create", 0, ERR | 1),
        ("keyctl", 0, ERR | 1),
        ("setpriority", 0, ERR | 1),
        ("kill", PID, ALLOW),  # its own process (raise, abort)
        ("kill", 1, ERR | 1),  # another one
        ("kill", 0xFFFFFFFF, ERR | 1),  # kill(-1): every process of the user
        ("kill", 0, ERR | 1),
        ("tgkill", PID, ALLOW),
        ("tgkill", PID + 1, ERR | 1),
        ("rt_sigqueueinfo", PID, ALLOW),
        ("rt_sigqueueinfo", PID + 1, ERR | 1),  # sigqueue to another process (SI_QUEUE)
        ("rt_tgsigqueueinfo", PID, ALLOW),
        ("rt_tgsigqueueinfo", PID + 1, ERR | 1),
        ("prlimit64", 0, ALLOW),  # getrlimit/setrlimit on itself
        ("prlimit64", PID, ALLOW),
        ("prlimit64", 1, ERR | 1),
        ("personality", 0xFFFFFFFF, ALLOW),  # the query
        ("personality", 0x0040000, ERR | 1),  # ADDR_NO_RANDOMIZE
    ],
)
def test_the_filter_program_decides_each_call(arch_name: str, name: str, arg0: int, verdict: int) -> None:
    assert _verdict(arch_name, name, arg0) == verdict


@pytest.mark.parametrize("arch_name", ["x86_64", "aarch64"])
@pytest.mark.parametrize(
    ("cmd", "verdict"),
    [(1, ALLOW), (3, ALLOW), (4, ALLOW), (1030, ALLOW), (8, ERR | 1), (10, ERR | 1), (15, ERR | 1)],
)
def test_fcntl_may_not_point_signals_at_another_process(arch_name: str, cmd: int, verdict: int) -> None:
    """F_GETFD, F_GETFL, F_SETFL, F_DUPFD_CLOEXEC pass; F_SETOWN, F_SETSIG, F_SETOWN_EX do not."""
    assert _verdict(arch_name, "fcntl", 3, cmd) == verdict


@pytest.mark.parametrize("name", ["fork", "vfork"])
def test_fork_and_vfork_are_refused_on_amd64(name: str) -> None:
    assert _verdict("x86_64", name) == ERR | 1


@pytest.mark.parametrize(("arch_name", "nr"), [("x86_64", 0), ("x86_64", 59), ("aarch64", 63), ("aarch64", 221)])
def test_ordinary_calls_are_allowed(arch_name: str, nr: int) -> None:
    """read and execve (amd64), read and execve (arm64)."""
    program = launcher.seccomp_program(arch_name, PID)
    assert _run(program, nr, launcher._AUDIT_ARCH[arch_name]) == ALLOW


def test_x32_calls_kill_the_tool_on_amd64() -> None:
    program = launcher.seccomp_program("x86_64", PID)
    assert _run(program, 0x40000000 + 41, launcher._AUDIT_ARCH["x86_64"]) == KILL


@pytest.mark.parametrize("arch_name", ["x86_64", "aarch64"])
def test_a_call_of_another_architecture_kills_the_tool(arch_name: str) -> None:
    program = launcher.seccomp_program(arch_name, PID)
    i386 = 0x40000003
    assert _run(program, 0, i386) == KILL


@pytest.mark.parametrize("arch_name", ["x86_64", "aarch64"])
def test_the_program_fits_and_jumps_stay_inside(arch_name: str) -> None:
    program = launcher.seccomp_program(arch_name, PID)
    assert len(program) < 256
    for pc, (code, jt, jf, _) in enumerate(program):
        if code not in (launcher._LD_ABS, launcher._RET):
            assert pc + 1 + max(jt, jf) < len(program)
    assert program[-1] == (launcher._RET, 0, 0, ALLOW)

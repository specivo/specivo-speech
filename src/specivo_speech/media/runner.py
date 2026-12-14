"""The one place that starts ffmpeg and ffprobe: ``run_media_tool``.

Every uploaded file is untrusted, and demuxers and decoders are the largest attack
surface of the service. A test fails when any other module of the package starts a
process (``tests/test_media_runner.py``). Rules:

- **No shell.** An argument list is passed to ``exec``. Templates are fixed in code;
  request values reach them only as validated numbers.
- **Paths:** the input and the output are the placeholders ``INPUT`` and ``OUTPUT``,
  filled in here with files inside the run's working directory (the job's scratch
  directory), checked after resolving links. No other argument may be an absolute path.
  ``-y`` (overwrite) is added only for an output inside that directory. In memory,
  ``PIPE_IN`` and ``PIPE_OUT`` read standard input and write standard output.
- **Input guard:** the protocol, container and decoder lists (``formats.InputGuard``)
  go right before ``-i``; a template without exactly one ``-i`` is refused, except the
  build queries ``-version``, ``-encoders`` and ``-muxers`` alone (``INFO_QUERIES``), which
  read no file.
- **Flags:** ``-nostdin`` (files), ``-hide_banner``, ``-nostats``, ``-loglevel error``.
- **Limits:** wall clock (the process group is killed), CPU time (``RLIMIT_CPU``),
  address space (``RLIMIT_AS``, Linux; macOS ignores it), output file size
  (``RLIMIT_FSIZE``, and a cap on standard output), no core dumps; standard error is
  kept up to ``stderr_bytes`` and the rest discarded.
- **Sandbox:** ``media/launcher.py`` (a fresh ``python -I -S``, because setting limits
  in the child of a threaded process, ``preexec_fn``, can deadlock) sets the limits,
  ``PR_SET_PDEATHSIG``, and Landlock (``MEDIA_SANDBOX``, ``media/sandbox.py``; ``required``
  on Linux until ``configure`` says otherwise). Rights per call: a probe reads its
  input file; a conversion reads its input and writes and truncates the output file
  the runner created for it (no file is created, renamed or removed by the tool; a
  call that says ``rereads_output``, the M4A muxer moving its index to the front, may
  read that one file back); a pipe run touches no file. No TCP connection. Then it ``exec``s the tool.
- **Output:** the caller takes the output with ``take_output`` (a copy, opened without
  following links, into a directory no call was granted, after everything the tool
  started is gone) and checks and keeps that copy.
- **Outcome:** the runner reaps the tool itself (``wait4``, with its CPU time) and says
  why it failed (``ToolFailed.reason``): ``exit`` (it refused the input), ``crash``
  (SIGSEGV, SIGABRT, ...: a decoder broke on the file), ``memory``, ``cpu``,
  ``timeout``, ``output``, or ``signal`` (killed from outside: the kernel's
  out-of-memory killer, an operator). A launcher that could not set up the sandbox
  raises ``SandboxFailed``.
- **Stop:** ``stop()`` is polled while the tool runs: a lost lease, a cancel or a
  shutdown kills the process group (``ToolStopped``). ``kill_all()`` kills every tool
  still running (the daemon calls it before it exits). A group is killed only while
  its leader is not reaped yet (never a reused process id), also after a clean exit.
  After every run ``sweep_orphans`` kills and reaps what the tool left in sessions of
  their own (the process is a child subreaper: ``sandbox.harden_process``).
- **Environment:** only ``PATH`` (the tool's directory), ``TMPDIR`` (the working
  directory) and ``LC_ALL=C``; the working directory is the run's directory.
"""

from __future__ import annotations

import contextlib
import enum
import json
import logging
import os
import resource
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from specivo_speech.core import metrics, tracing
from specivo_speech.core.error_text import OwnMessage
from specivo_speech.media import launcher
from specivo_speech.media.formats import InputGuard

log = logging.getLogger("media.runner")

_TICK_SECS = 0.05
_QUICK_WAIT_SECS = 0.002
_QUICK_LOOKS = 50


def _waits() -> Iterator[float]:
    """The pauses between looks at a running tool: every 2 ms for the first 0.1 s, then
    every ``_TICK_SECS``. A short run (a realtime decode takes tens of milliseconds) is
    reaped within 2 ms of its exit; a long one costs a look every tick."""
    for _ in range(_QUICK_LOOKS):
        yield _QUICK_WAIT_SECS
    while True:
        yield _TICK_SECS


_STREAM_CHUNK = 64 * 1024


class Tool(enum.StrEnum):
    FFMPEG = "ffmpeg"
    FFPROBE = "ffprobe"


class RunResult(enum.StrEnum):
    """How a run ended (``speech_media_tool_runs_total{result}``, ``ToolFailed.reason``)."""

    OK = "ok"
    EXIT = "exit"
    CRASH = "crash"
    MEMORY = "memory"
    CPU = "cpu"
    TIMEOUT = "timeout"
    OUTPUT = "output"
    SIGNAL = "signal"
    STOPPED = "stopped"
    SANDBOX = "sandbox"
    ERROR = "error"


class _Slot(enum.Enum):
    INPUT = "input"
    OUTPUT = "output"
    PIPE_IN = "pipe:0"
    PIPE_OUT = "pipe:1"


INPUT = _Slot.INPUT
OUTPUT = _Slot.OUTPUT
PIPE_IN = _Slot.PIPE_IN
PIPE_OUT = _Slot.PIPE_OUT

Arg = str | _Slot


@dataclass(frozen=True)
class ToolLimits:
    wall_secs: float
    cpu_secs: int
    # 0: no address-space limit (the container's memory limit applies).
    memory_bytes: int
    # The largest output file, and the most a tool may write to standard output.
    output_bytes: int
    stderr_bytes: int = 16 * 1024


@dataclass(frozen=True)
class ToolResult:
    returncode: int
    stdout: bytes
    # The beginning of standard error. It can quote the file's metadata: log it at
    # debug level only, never show it to a client.
    stderr: str
    seconds: float
    cpu_secs: float = 0.0


# Signals that mean the tool broke on its input (a decoder bug): not worth a retry.
CRASH_SIGNALS = frozenset({signal.SIGSEGV, signal.SIGABRT, signal.SIGBUS, signal.SIGILL, signal.SIGFPE, signal.SIGSYS})
# Reasons that mean a limit of the deployment stopped the tool (``media_limit_exceeded``).
LIMIT_REASONS = frozenset({RunResult.TIMEOUT, RunResult.CPU, RunResult.OUTPUT, RunResult.MEMORY})
_OUT_OF_MEMORY = ("cannot allocate memory", "out of memory", "enomem")
# ffmpeg writes this when the silence of a gap did not fit in its memory (``media.timeline``).
# It then goes on and exits with 0, and everything after the gap is too early.
_SHORT_FILL = b"Failed to compensate for timestamp delta"


class ToolFailed(OwnMessage):
    """The tool did not finish cleanly. ``reason``: ``exit`` (it refused the input),
    ``crash`` (it died of SIGSEGV, SIGABRT, ... on the input), ``memory`` (its address
    space limit), ``cpu``, ``timeout``, ``output`` (a size limit), or ``signal``
    (killed from outside, e.g. by the kernel's out-of-memory killer: worth another
    attempt)."""

    def __init__(self, reason: RunResult, result: ToolResult) -> None:
        super().__init__(f"{reason} (exit {result.returncode})")
        self.reason = reason
        self.result = result


class ToolStopped(Exception):
    """The run was stopped from outside (lease lost, cancel, shutdown)."""


class SandboxFailed(OwnMessage, RuntimeError):
    """The launcher could not set up the limits or the sandbox: the tool did not run.
    Not the input's fault. The message is the launcher's own (the tool cannot fake it)."""


class UnsafeInvocation(ValueError):
    """A template or a path that breaks the runner's rules (a bug, never input)."""


_LAUNCHER = Path(__file__).with_name("launcher.py")
# The directories a tool may execute and read from (the launcher adds its own binary's).
_EXEC_DIRS = ("/usr", "/lib", "/lib64", "/lib32", "/bin")

_LINUX = sys.platform.startswith("linux")


# ``required`` on Linux until ``media.sandbox.check`` sets the deployment's mode: a run
# before that never goes without Landlock by accident.
def _default_mode() -> str:
    return "required" if _LINUX else "off"


_sandbox_mode = _default_mode()


def configure(sandbox_mode: str) -> None:
    """The sandbox mode of every later run (``media.sandbox.check`` sets it at start)."""
    global _sandbox_mode
    _sandbox_mode = sandbox_mode


def sandbox_mode() -> str:
    return _sandbox_mode


_running: set[subprocess.Popen] = set()
_running_lock = threading.Lock()


def kill_all() -> int:
    """Kill every tool still running (process groups); returns how many. Under the lock
    that reaping takes, so no group is killed after its leader was reaped."""
    with _running_lock:
        procs = list(_running)
        for proc in procs:
            _kill(proc)
    return len(procs)


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


# How often the orphan sweep looks again for processes that a killed one left behind.
_SWEEP_ROUNDS = 100


def _children() -> list[int]:
    """This process's children (every thread's), from ``/proc``: the ``children`` files,
    or, on a kernel without them, every process whose parent is this one."""
    if not Path(f"/proc/self/task/{os.getpid()}/children").exists():
        return [pid for pid in _numbered(Path("/proc")) if _field(pid, 1) == os.getpid()]
    found: list[int] = []
    for task in Path("/proc/self/task").iterdir():
        try:
            found += [int(pid) for pid in (task / "children").read_text().split()]
        except (FileNotFoundError, ProcessLookupError):
            continue  # the thread ended
    return found


def _numbered(directory: Path) -> list[int]:
    return [int(entry.name) for entry in directory.iterdir() if entry.name.isdigit()]


def _field(pid: int, index: int) -> int | None:
    """A number of ``/proc/<pid>/stat`` after the command (0: state, 1: parent,
    2: group, 3: session), also of a zombie; None when the process is gone."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    # pid (comm) state ppid pgrp session ...: comm may hold spaces and parentheses.
    value = text[text.rindex(")") + 2 :].split()[index]
    return int(value) if value.lstrip("-").isdigit() else None


def _session(pid: int) -> int | None:
    return _field(pid, 3)


def _zombie(pid: int) -> bool:
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return text[text.rindex(")") + 2 :].split()[0] == "Z"


def _reap_own_zombies(own: int) -> None:
    """Reap ended children in this process's own session that are not running tools
    (something a library started, an orphan reparented here): a subreaper collects
    every orphan, and nobody else waits for these. Live children are left alone."""
    with _running_lock:
        tools = {proc.pid for proc in _running}
        zombies = [pid for pid in _children() if pid not in tools and _session(pid) == own and _zombie(pid)]
    for pid in zombies:
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)


def sweep_orphans() -> int:
    """Kill and reap every child of this process that a tool left behind; how many.

    The daemon and the realtime worker are child subreapers (``sandbox.harden_process``):
    a process a tool started that outlived it, even in a session of its own
    (``setsid``, out of reach of the group kill and of ``PR_SET_PDEATHSIG``), becomes
    their child. Every child in another session than this process's own that is not a
    running tool is such a leftover. Repeated until none is left: a killed one's own
    children come next. Ended children of this process's own session that are not
    tools are reaped too, so a daemon that also runs a model collects no zombies.
    Linux only (nothing elsewhere)."""
    if not _LINUX:
        return 0
    own = os.getsid(0)
    _reap_own_zombies(own)
    swept = 0
    for _ in range(_SWEEP_ROUNDS):
        with _running_lock:
            tools = {proc.pid for proc in _running}
            strays = [pid for pid in _children() if pid not in tools and _session(pid) not in (own, None)]
            for pid in strays:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
        if not strays:
            return swept
        stuck = _reap_killed(strays, time.monotonic() + _REAP_DEADLINE_SECS)
        swept += len(strays)
        if stuck:
            # Killed but not dead yet (uninterruptible sleep, e.g. on a hung file system):
            # never block the job's thread on them; a later sweep reaps them.
            log.error("%d processes a media tool left behind did not die after SIGKILL; reaped later", len(stuck))
            return swept
    log.error("Processes left behind by a media tool are still being started after %d rounds", _SWEEP_ROUNDS)
    return swept


# How long one sweep waits for the processes it killed to die before it goes on.
_REAP_DEADLINE_SECS = 5.0
_REAP_POLL_SECS = 0.01


def _reap_killed(pids: list[int], deadline: float) -> list[int]:
    """Reap ``pids`` (already sent SIGKILL) without blocking: ``WNOHANG`` until each is
    collected or ``deadline`` (``time.monotonic``) passes; the ones still not reaped."""
    waiting = list(pids)
    while waiting:
        left = []
        for pid in waiting:
            try:
                done, _ = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                continue  # reaped elsewhere, or not our child any more
            if done == 0:
                left.append(pid)
        waiting = left
        if not waiting or time.monotonic() >= deadline:
            break
        time.sleep(_REAP_POLL_SECS)
    return waiting


def _inside(workdir: Path, candidate: Path, *, must_exist: bool) -> Path:
    resolved = candidate.resolve()
    if resolved.parent != workdir and workdir not in resolved.parents:
        raise UnsafeInvocation("a tool path outside the working directory")
    if must_exist and (candidate.is_symlink() or not resolved.is_file()):
        raise UnsafeInvocation("the tool input is not a regular file")
    if not must_exist and resolved.exists() and (candidate.is_symlink() or not resolved.is_file()):
        raise UnsafeInvocation("the tool output is not a regular file")
    return resolved


@dataclass(frozen=True)
class _Paths:
    workdir: Path
    input_path: Path | None
    output_path: Path | None


# The templates that read no file: ffmpeg's own build information (the version for
# ``doctor``, the encoders and muxers a media worker checks at its start). Nothing else runs
# without an input.
INFO_QUERIES: frozenset[tuple[str, ...]] = frozenset({("-version",), ("-encoders",), ("-muxers",)})


def _fill(args: Sequence[Arg], paths: _Paths, guard: InputGuard) -> list[str]:
    """The argument list with the guard before ``-i`` and the slots filled in."""
    if tuple(args) in INFO_QUERIES:
        return [str(a) for a in args]
    if sum(1 for a in args if a == "-i") != 1:
        raise UnsafeInvocation("a tool template needs exactly one -i")
    out: list[str] = []
    for arg in args:
        if arg == "-i":
            out += guard.options()
        if isinstance(arg, _Slot):
            out.append(_slot(arg, paths))
            continue
        if arg.startswith("/") or "://" in arg:
            raise UnsafeInvocation("paths and URLs enter a template only as INPUT or OUTPUT")
        out.append(arg)
    return out


def _slot(slot: _Slot, paths: _Paths) -> str:
    # ``file:`` names the protocol: a path is never read as another protocol or option.
    if slot is INPUT:
        if paths.input_path is None:
            raise UnsafeInvocation("INPUT without an input path")
        return f"file:{_inside(paths.workdir, paths.input_path, must_exist=True)}"
    if slot is OUTPUT:
        if paths.output_path is None:
            raise UnsafeInvocation("OUTPUT without an output path")
        return f"file:{_inside(paths.workdir, paths.output_path, must_exist=False)}"
    return slot.value


def _common_flags(program: Tool, args: Sequence[Arg]) -> list[str]:
    flags = ["-hide_banner", "-loglevel", "error"]
    if program is Tool.FFMPEG:
        flags += ["-nostats"]
        if PIPE_IN not in args:
            flags.insert(0, "-nostdin")
        if OUTPUT in args:
            flags.append("-y")  # the output is a file of our own in the working directory
    return flags


def _executable(program: Tool) -> str:
    found = shutil.which(program.value)
    if found is None:
        raise FileNotFoundError(f"{program.value} is not installed")
    return found


@dataclass(frozen=True)
class ToolCall:
    """What runs: the tool, its template, the input guard, and the limits."""

    program: Tool
    args: Sequence[Arg]
    guard: InputGuard
    limits: ToolLimits
    # The tool reads back the output it wrote (the MP4 muxer's ``+faststart`` moves the
    # index to the front): the output file is granted read as well as write.
    rereads_output: bool = False


@dataclass(frozen=True)
class ToolIO:
    """Where it runs and what it reads and writes: files inside ``workdir`` for
    ``INPUT`` and ``OUTPUT``, or bytes on standard input for ``PIPE_IN``."""

    workdir: Path
    input_path: Path | None = None
    output_path: Path | None = None
    stdin: bytes | None = None
    # Given what the tool writes to standard output, as it arrives; the result then holds none.
    stdout: Callable[[bytes], None] | None = None


def run_media_tool(call: ToolCall, io: ToolIO, stop: Callable[[], bool] | None = None) -> ToolResult:
    """Run ``call`` under the rules of the module docstring.

    Returns the result of a clean exit (code 0); raises ``ToolFailed`` otherwise,
    ``ToolStopped`` when ``stop()`` turned true, ``UnsafeInvocation`` for a template or
    path that breaks the rules.
    """
    if not isinstance(call.program, Tool):
        raise UnsafeInvocation("only ffmpeg and ffprobe are run")
    base = io.workdir.resolve()
    if not base.is_dir():
        raise UnsafeInvocation("the working directory does not exist")
    if (io.stdin is None) == (PIPE_IN in call.args):
        raise UnsafeInvocation("standard input is given exactly when the template reads PIPE_IN")
    paths = _Paths(base, io.input_path, io.output_path)
    argv = [_executable(call.program), *_common_flags(call.program, call.args), *_fill(call.args, paths, call.guard)]
    command = _Command(argv, base, _grants(call.args, paths, rereads=call.rereads_output))
    operation = str(call.program)
    started, result = time.monotonic(), str(RunResult.OK)
    with tracing.span("media.tool", media_operation=operation) as span:
        try:
            return _Run(command, call.limits, io, stop or (lambda: False)).run()
        except ToolFailed as exc:
            result = str(exc.reason)
            raise
        except ToolStopped:
            result = str(RunResult.STOPPED)
            raise
        except SandboxFailed:
            result = str(RunResult.SANDBOX)
            raise
        except BaseException:
            result = str(RunResult.ERROR)
            raise
        finally:
            span.set("media.result", str(result))
            metrics.MEDIA_TOOL_RUNS.labels(operation, metrics.label(result)).inc()
            metrics.MEDIA_TOOL_SECONDS.labels(operation, metrics.label(result)).observe(time.monotonic() - started)


def prime_metrics() -> None:
    """``speech_media_tool_runs_total`` of every tool and result at 0, and the time of the
    runs that succeed (``speech_media_tool_seconds``), for a process that runs the tools."""
    metrics.prime(metrics.MEDIA_TOOL_RUNS, [(tool, result) for tool in Tool for result in RunResult])
    metrics.prime(metrics.MEDIA_TOOL_SECONDS, [(tool, RunResult.OK) for tool in Tool])


def _grants(args: Sequence[Arg], paths: _Paths, *, rereads: bool = False) -> list[list[str]]:
    """What this one call may touch (Landlock): read its input file, write and truncate
    its output file, which is created here (empty, mode 0600) so the tool needs no right
    to create one; ``rereads``: read that output file too. A pipe run gets nothing."""
    grants: list[list[str]] = []
    if INPUT in args and paths.input_path is not None:
        grants.append([str(paths.input_path.resolve()), "read"])
    if OUTPUT in args and paths.output_path is not None:
        output = paths.output_path.resolve()
        fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.close(fd)
        grants.append([str(output), "readwrite" if rereads else "write"])
    return grants


def take_output(path: Path, target_dir: Path, max_bytes: int) -> Path:
    """A copy of the tool's output ``path`` in ``target_dir`` (a directory no call was
    granted), made after the tool and everything it started are gone: the copy is what
    gets checked and kept. ``path`` is opened without following a link and must be a
    regular file no larger than ``max_bytes`` (``UnsafeInvocation`` otherwise)."""
    target = target_dir / path.name
    try:
        # O_NONBLOCK: a FIFO in its place must not block the open (no effect on a file).
        src = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        raise UnsafeInvocation("the tool output cannot be opened as a file") from exc
    try:
        st = os.fstat(src)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            raise UnsafeInvocation("the tool output is not a regular file of the allowed size")
        dst = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with open(src, "rb", closefd=False) as reader, open(dst, "wb") as writer:
            copied = 0
            while chunk := reader.read(_STREAM_CHUNK * 16):
                copied += len(chunk)
                if copied > max_bytes:
                    raise UnsafeInvocation("the tool output grew while it was copied")
                writer.write(chunk)
    finally:
        os.close(src)
    return target


@dataclass(frozen=True)
class _Command:
    """The filled-in argument list, where it runs, and the files it may touch."""

    argv: list[str]
    workdir: Path
    grants: list[list[str]]


class _Run:
    """One process: its pipes, its watch loop and its result."""

    def __init__(self, command: _Command, limits: ToolLimits, io: ToolIO, stop: Callable[[], bool]) -> None:
        self.argv, self.workdir, self.grants = command.argv, command.workdir, command.grants
        self.limits, self.stdin, self.sink, self.stop = limits, io.stdin, io.stdout, stop
        # The launcher's failure line carries it: a tool cannot fake one.
        self.token = secrets.token_hex(8)
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.output_exceeded = threading.Event()
        self.short_fill = False
        self.cpu_secs = 0.0

    def _launcher(self) -> list[str]:
        tool_dir = os.path.dirname(self.argv[0])
        config = {
            "ppid": os.getpid(),
            "sandbox": _sandbox_mode,
            "limits": {
                "memory": self.limits.memory_bytes if self.limits.memory_bytes > 0 else -1,
                "cpu": self.limits.cpu_secs,
                "fsize": max(self.limits.output_bytes, 1),
            },
            "exec_dirs": sorted({*_EXEC_DIRS, tool_dir}),
            "grants": self.grants,
            "token": self.token,
        }
        return [sys.executable, "-I", "-S", str(_LAUNCHER), json.dumps(config)]

    def run(self) -> ToolResult:
        env = {"PATH": os.path.dirname(self.argv[0]), "TMPDIR": str(self.workdir), "LC_ALL": "C"}
        started = time.monotonic()
        with _running_lock:  # tracked before an orphan sweep can see it
            proc = subprocess.Popen(
                [*self._launcher(), *self.argv],
                stdin=subprocess.PIPE if self.stdin is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self.workdir,
                env=env,
                start_new_session=True,
                close_fds=True,
            )
            _running.add(proc)
        threads = self._pumps(proc)
        reason: str | None = "error"
        try:
            reason = self._watch(proc, started)
        finally:
            if reason is not None:
                with _running_lock:
                    _kill(proc)  # the group, while its leader is not reaped: no reused pid
                    _running.discard(proc)
                self._reap(proc, block=True)
            if swept := sweep_orphans():
                log.warning("Killed %d processes a media tool left running", swept)
            for thread in threads:
                thread.join(5)
        if reason is None and self.output_exceeded.is_set():
            reason = RunResult.OUTPUT  # it exited on the closed pipe before the watch saw the flag
        result = ToolResult(
            returncode=proc.returncode,
            stdout=bytes(self.stdout),
            stderr=self.stderr.decode("utf-8", "replace"),
            seconds=round(time.monotonic() - started, 3),
            cpu_secs=round(self.cpu_secs, 3),
        )
        return self._judge(reason, result)

    def _reap(self, proc: subprocess.Popen, *, block: bool) -> bool:
        """Collect the exit status and the CPU time; False while it still runs. A
        non-blocking reap leaves the running set in the same step (see ``kill_all``).

        A tool that exited on its own may leave processes of its group behind: on
        Linux the exit is seen without reaping (``waitid(WNOWAIT)``), the group is
        killed while the leader is a zombie (its id cannot be reused yet), then the
        leader is reaped. Elsewhere (macOS, development) the group is killed right
        after the reap."""
        if proc.returncode is not None:
            return True
        if block:
            return self._collect(proc, os.wait4(proc.pid, 0))
        with _running_lock:
            if _LINUX:
                if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                    return False
                _kill(proc)
                self._collect(proc, os.wait4(proc.pid, 0))
            else:
                if not self._collect(proc, os.wait4(proc.pid, os.WNOHANG)):
                    return False
                _kill(proc)
            _running.discard(proc)
        return True

    def _collect(self, proc: subprocess.Popen, waited: tuple[int, int, resource.struct_rusage]) -> bool:
        pid, status, usage = waited
        if pid == 0:
            return False
        proc.returncode = os.waitstatus_to_exitcode(status)
        self.cpu_secs = usage.ru_utime + usage.ru_stime
        return True

    def _watch(self, proc: subprocess.Popen, started: float) -> RunResult | None:
        """Wait for the exit; the reason it is to be killed, or None once it exited."""
        deadline = started + self.limits.wall_secs
        waits = _waits()
        while not self._reap(proc, block=False):
            if self.stop():
                return RunResult.STOPPED
            if self.output_exceeded.is_set():
                return RunResult.OUTPUT
            if self.short_fill:
                return RunResult.MEMORY
            if time.monotonic() > deadline:
                return RunResult.TIMEOUT
            time.sleep(next(waits))
        return None

    def _judge(self, killed: RunResult | None, result: ToolResult) -> ToolResult:
        if killed == RunResult.STOPPED:
            raise ToolStopped()
        if killed is not None:
            raise ToolFailed(killed, result)
        code = result.returncode
        if code == 0 and self.short_fill:
            raise ToolFailed(RunResult.MEMORY, result)
        if code == 0:
            return result
        marker = f"{launcher.MARKER}{self.token} "
        if code == launcher.SETUP_FAILED and result.stderr.startswith(marker):
            raise SandboxFailed(f"{launcher.MARKER} {result.stderr[len(marker) :].strip()[:300]}")
        raise ToolFailed(self._reason(code, result), result)

    def _reason(self, code: int, result: ToolResult) -> RunResult:
        """Why a tool that exited on its own failed. A crash signal comes first: the
        tool's own words (an out-of-memory message) never hide one."""
        over_cpu = result.cpu_secs >= self.limits.cpu_secs - 0.05
        sig = -code if code < 0 else 0
        if sig in CRASH_SIGNALS:
            return RunResult.CRASH
        if any(text in result.stderr.lower() for text in _OUT_OF_MEMORY):
            return RunResult.MEMORY
        if code > 0:
            return self._exit_reason(code, result, over_cpu=over_cpu)
        if sig == signal.SIGXCPU or (sig == signal.SIGKILL and over_cpu):
            return RunResult.CPU  # the soft limit, or the hard limit one second later
        if sig == signal.SIGXFSZ:
            return RunResult.OUTPUT
        return RunResult.SIGNAL

    @staticmethod
    def _exit_reason(code: int, result: ToolResult, *, over_cpu: bool) -> RunResult:
        if "file too large" in result.stderr.lower():
            return RunResult.OUTPUT  # EFBIG: RLIMIT_FSIZE with SIGXFSZ ignored (LC_ALL=C: the text is fixed)
        # ffmpeg catches SIGXCPU and exits 255.
        return RunResult.CPU if code == 255 and over_cpu else RunResult.EXIT

    def _pumps(self, proc: subprocess.Popen) -> list[threading.Thread]:
        assert proc.stdout is not None and proc.stderr is not None
        threads = [
            threading.Thread(target=self._read_stdout, args=(proc.stdout,), daemon=True),
            threading.Thread(target=self._read_stderr, args=(proc.stderr,), daemon=True),
        ]
        if self.stdin is not None:
            assert proc.stdin is not None
            threads.append(threading.Thread(target=self._write_stdin, args=(proc.stdin, self.stdin), daemon=True))
        for thread in threads:
            thread.start()
        return threads

    def _read_stdout(self, stream: IO[bytes]) -> None:
        read = 0
        with stream:
            while chunk := stream.read(_STREAM_CHUNK):
                read += len(chunk)
                if read > self.limits.output_bytes:
                    self.output_exceeded.set()
                    return
                if self.sink is None:
                    self.stdout += chunk
                else:
                    self.sink(chunk)

    def _read_stderr(self, stream: IO[bytes]) -> None:
        before = b""
        with stream:
            while chunk := stream.read(_STREAM_CHUNK):
                # In all of it, also past what is kept.
                self.short_fill = self.short_fill or _SHORT_FILL in before + chunk
                before = chunk[-len(_SHORT_FILL) :]
                room = self.limits.stderr_bytes - len(self.stderr)
                if room > 0:
                    self.stderr += chunk[:room]  # the rest is read and dropped

    @staticmethod
    def _write_stdin(stream: IO[bytes], data: bytes) -> None:
        try:
            with stream:
                stream.write(data)
        except (BrokenPipeError, ValueError, OSError):
            pass  # the tool stopped reading: its exit status tells why

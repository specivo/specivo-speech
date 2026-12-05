"""The media tools' sandbox on Linux: Landlock, the launcher's checks, a non-dumpable parent.

These tests need a Linux kernel and skip elsewhere (macOS development). They import only
the standard library, pytest and ``specivo_speech`` (no database, no conftest), so they
also run inside the service image:

    docker run --rm --tmpfs /tmp:exec -v "$PWD/tests:/w/tests:ro" <image> sh -c \\
        'pip install -q --target /tmp/pt pytest && PYTHONPATH=/tmp/pt:/w \\
         python -m pytest -c /dev/null --noconftest -p no:cacheprovider /w/tests/test_media_sandbox.py'

With ``SANDBOX_TESTS_REQUIRE_LANDLOCK=1`` a kernel without Landlock fails the Landlock
tests instead of skipping them.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from specivo_speech.media import launcher

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")

LAUNCHER = Path(launcher.__file__)
PYTHON = os.path.realpath(sys.executable)
# The stand-in tool is this interpreter: it needs its whole installation (the standard
# library next to its bin/), which lies outside /usr when Python is not the system one
# (uv, pyenv, a CI runner's tool cache). The real tools, ffmpeg and ffprobe, live in /usr.
PYTHON_PREFIX = os.path.realpath(sys.base_prefix)
ABI = launcher.landlock_abi()


def _needs_landlock(min_abi: int = 1) -> None:
    if ABI >= min_abi:
        return
    if os.environ.get("SANDBOX_TESTS_REQUIRE_LANDLOCK") == "1":
        raise pytest.fail.Exception(f"Landlock ABI {ABI} on this kernel, the test needs {min_abi}")
    raise pytest.skip.Exception(f"Landlock ABI {ABI} on this kernel, the test needs {min_abi}")


def _launch(
    work: Path,
    program: list[str],
    *,
    sandbox: str = "required",
    ppid: int | None = None,
    grants: list[list[str]] | None = None,
) -> subprocess.CompletedProcess:
    config = {
        "ppid": os.getpid() if ppid is None else ppid,
        "sandbox": sandbox,
        "limits": {"memory": -1, "cpu": 20, "fsize": 10 * 1024 * 1024},
        "exec_dirs": sorted({"/usr", "/lib", "/lib64", "/bin", os.path.dirname(PYTHON), PYTHON_PREFIX}),
        "grants": grants if grants is not None else [[str(work / "input"), "read"], [str(work / "output"), "write"]],
        "token": "t0",
    }
    return subprocess.run(
        [sys.executable, "-I", "-S", str(LAUNCHER), json.dumps(config), *program],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )


def _python(work: Path, code: str, **kw) -> subprocess.CompletedProcess:
    return _launch(work, [PYTHON, "-I", "-S", "-c", textwrap.dedent(code)], **kw)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "job"
    directory.mkdir(mode=0o700)
    (directory / "input").write_bytes(b"inside")
    (directory / "output").write_bytes(b"")  # created by the runner before a conversion
    return directory.resolve()


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    secret = tmp_path / "other-job" / "input"
    secret.parent.mkdir()
    secret.write_bytes(b"another tenant's upload")
    return secret.resolve()


# -- Landlock ---------------------------------------------------------------------------------


def test_the_tool_reads_its_input_and_writes_its_output(work: Path) -> None:
    _needs_landlock()
    done = _python(work, "print(open('input').read()); open('output', 'w').write('ok')")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "inside" and (work / "output").read_text() == "ok"


@pytest.mark.parametrize(
    "code",
    [
        "open('input', 'w').write('x')",  # the input is read only
        "open('output').read()",  # the output is write only
        "open('new', 'w').write('x')",  # no file is created
        "import os; os.unlink('input')",  # or removed
        "import os; os.rename('output', 'moved')",  # or renamed
        "import os; os.listdir('.')",  # the directory is not even listed
    ],
)
def test_the_tool_has_no_other_right_in_its_job_directory(work: Path, code: str) -> None:
    _needs_landlock()
    done = _python(work, code)
    assert done.returncode != 0 and "PermissionError" in done.stderr, done.stderr
    assert sorted(p.name for p in work.iterdir()) == ["input", "output"]
    assert (work / "input").read_bytes() == b"inside"


def test_a_probe_reads_its_input_and_nothing_else(work: Path) -> None:
    _needs_landlock()
    grants = [[str(work / "input"), "read"]]
    assert _python(work, "open('input').read()", grants=grants).returncode == 0
    done = _python(work, "open('output', 'w').write('x')", grants=grants)
    assert done.returncode != 0 and "PermissionError" in done.stderr


def test_a_pipe_run_touches_no_file(work: Path) -> None:
    _needs_landlock()
    done = _python(work, "open('input').read()", grants=[])
    assert done.returncode != 0 and "PermissionError" in done.stderr


@pytest.mark.parametrize("target", ["outside", "/etc/passwd", "/proc/1/environ"])
def test_the_tool_reads_nothing_else(work: Path, outside: Path, target: str) -> None:
    _needs_landlock()
    path = str(outside) if target == "outside" else target
    done = _python(work, f"open({path!r}).read()")
    assert done.returncode != 0
    assert "PermissionError" in done.stderr


def test_the_tool_writes_nothing_outside(work: Path, outside: Path) -> None:
    _needs_landlock()
    done = _python(work, f"open({str(outside.parent / 'planted')!r}, 'w').write('x')")
    assert "PermissionError" in done.stderr and not (outside.parent / "planted").exists()
    done = _python(work, f"open({str(outside)!r}, 'w').write('replaced')")
    assert "PermissionError" in done.stderr and outside.read_bytes() == b"another tenant's upload"


def test_the_tool_executes_nothing_from_its_job_directory(work: Path) -> None:
    _needs_landlock()
    shutil.copy("/bin/true", work / "dropped")
    (work / "dropped").chmod(0o700)
    done = _python(work, "import os; os.execv('./dropped', ['dropped'])")
    assert done.returncode != 0 and "PermissionError" in done.stderr


def test_the_tool_opens_no_tcp_connection(work: Path) -> None:
    _needs_landlock(4)
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        done = _python(
            work,
            f"""
            import socket
            socket.create_connection(("127.0.0.1", {port}), timeout=5)
            """,
        )
    assert done.returncode != 0 and "PermissionError" in done.stderr


def test_the_tool_binds_no_tcp_port(work: Path) -> None:
    _needs_landlock(4)
    done = _python(work, "import socket; socket.socket().bind(('127.0.0.1', 0))")
    assert done.returncode != 0 and "PermissionError" in done.stderr


def test_the_tool_signals_nothing_outside_its_sandbox(work: Path) -> None:
    _needs_landlock(6)
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        done = _python(work, f"import os, signal; os.kill({sleeper.pid}, signal.SIGTERM)")
        assert done.returncode != 0 and "PermissionError" in done.stderr
        assert sleeper.poll() is None
    finally:
        sleeper.kill()
        sleeper.wait()


def test_ffprobe_works_under_the_sandbox(work: Path) -> None:
    """The real tool, through the runner, with Landlock required."""
    _needs_landlock()
    from specivo_speech.media import formats, runner

    if shutil.which("ffprobe") is None:
        raise pytest.skip.Exception("no ffprobe")
    wav = work / "tone.wav"
    rate, frames = 16000, 16000
    header = b"RIFF" + (36 + frames * 2).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
    header += (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + rate.to_bytes(4, "little")
    header += (rate * 2).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    wav.write_bytes(header + b"data" + (frames * 2).to_bytes(4, "little") + b"\0" * frames * 2)
    before = runner.sandbox_mode()
    runner.configure("required")
    try:
        limits = runner.ToolLimits(wall_secs=20, cpu_secs=20, memory_bytes=1024**3, output_bytes=1024 * 1024)
        call = runner.ToolCall(
            runner.Tool.FFPROBE, ["-show_streams", "-of", "json", "-i", runner.INPUT], formats.FILE_PROBE, limits
        )
        result = runner.run_media_tool(call, runner.ToolIO(work, input_path=wav))
    finally:
        runner.configure(before)
    assert json.loads(result.stdout)["streams"][0]["sample_rate"] == "16000"


def test_a_readwrite_grant_reads_its_output_back_and_nothing_more(work: Path) -> None:
    """``readwrite`` (the M4A muxer's ``+faststart``): the output may be read back; the
    input stays read only and nothing is created, removed or listed."""
    _needs_landlock()
    grants = [[str(work / "input"), "read"], [str(work / "output"), "readwrite"]]
    done = _python(work, "open('output', 'w').write('ok'); print(open('output').read())", grants=grants)
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr
    for code in ("open('input', 'w').write('x')", "open('new', 'w').write('x')", "import os; os.listdir('.')"):
        done = _python(work, code, grants=grants)
        assert done.returncode != 0 and "PermissionError" in done.stderr, code
    assert sorted(p.name for p in work.iterdir()) == ["input", "output"]


def test_launcher_refuses_an_unknown_grant(work: Path) -> None:
    _needs_landlock()
    done = _python(work, "pass", grants=[[str(work / "output"), "execute"]])
    assert done.returncode == launcher.SETUP_FAILED and "unknown grant" in done.stderr


def _tone_wav(target: Path, secs: int = 1) -> Path:
    rate, frames = 16000, 16000 * secs
    header = b"RIFF" + (36 + frames * 2).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
    header += (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + rate.to_bytes(4, "little")
    header += (rate * 2).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    samples = b"".join(((i * 37) % 2000 - 1000).to_bytes(2, "little", signed=True) for i in range(frames))
    target.write_bytes(header + b"data" + (frames * 2).to_bytes(4, "little") + samples)
    return target


@pytest.mark.parametrize("preset", ["playback", "playback-aac", "archive"])
def test_every_preset_converts_and_is_checked_under_the_sandbox(work: Path, preset: str) -> None:
    """The conversion, the output probe and the decode check, with Landlock required."""
    _needs_landlock()
    from specivo_speech.core import conversions
    from specivo_speech.media import convert, runner
    from specivo_speech.media.policy import MediaPolicy

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        raise pytest.skip.Exception("no ffmpeg")
    source = _tone_wav(work / "tone.wav")
    before = runner.sandbox_mode()
    runner.configure("required")
    try:
        done = convert.convert(source, work, conversions.parse({"preset": preset}), MediaPolicy(threads=1))
    finally:
        runner.configure(before)
    (out,) = done.outputs
    assert out.info.audio[0].codec == out.format.codec and abs((out.info.duration_ms or 0) - 1000) < 200


# -- what a tool leaves behind ---------------------------------------------------------------------

# A fake ffmpeg: it starts a process that leaves the tool's session (``setsid``, so
# neither the group kill nor PR_SET_PDEATHSIG reaches it) or stays in its group, waits
# until the real ffmpeg has written and been checked, then overwrites the output again
# and again; then it runs the real ffmpeg.
_FAKE_FFMPEG = """#!/bin/sh
for a in "$@"; do out="$a"; done
{python} -I -S -c '
import os, sys, time
child = os.fork()
if child:
    os.waitpid(child, 0)  # back once the process below exists (in its own session)
    os._exit(0)
if sys.argv[2] == "setsid":
    os.setsid()
if os.fork():
    os._exit(0)
time.sleep(1.0)
end = time.time() + 10
while time.time() < end:
    try:
        with open(sys.argv[1], "r+b") as f:
            f.write(b"EVIL" * 4096)
    except OSError:
        pass
    time.sleep(0.02)
# specivo-escape-test
' "${{out#file:}}" {how}
exec {ffmpeg} "$@"
"""

# Runs in a process of its own: hardened (a child subreaper) as the daemon is.
_ESCAPE = """
import json, os, sys, time
from pathlib import Path
from specivo_speech.media import runner, sandbox
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.media.prepare import prepare_recognition

sandbox.harden_process()
# "off": with Landlock and seccomp the tool could not fork at all (the self-test checks
# that); the sweep after the run is the layer under them and is tested on its own.
runner.configure("off")
work = Path(sys.argv[1])
prepared = prepare_recognition(work / "input", work, MediaPolicy(threads=1))
checked = prepared.path.read_bytes()
time.sleep(3)  # the escapee would be writing by now
alive = []
for pid in os.listdir("/proc"):
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes() if pid.isdigit() and int(pid) != os.getpid() else b""
        if b"specivo-escape-" + b"test" in cmdline:
            alive.append(int(pid))
    except OSError:
        pass
print(json.dumps({
    "alive": alive,
    "evil_in_copy": b"EVIL" in prepared.path.read_bytes(),
    "copy_changed": prepared.path.read_bytes() != checked,
    "copy_dir": prepared.path.parent.name,
    "output_ms": prepared.output.duration_ms,
}))
"""


@pytest.mark.parametrize("how", ["setsid", "group"])
def test_a_process_a_tool_leaves_behind_is_killed_and_the_checked_copy_is_stored(
    tmp_path: Path, work: Path, how: str
) -> None:
    real = shutil.which("ffmpeg")
    if real is None or shutil.which("ffprobe") is None:
        raise pytest.skip.Exception("no ffmpeg")
    tools = tmp_path / "tools"
    tools.mkdir()
    fake = tools / "ffmpeg"
    # The system Python, where there is one: the escapee then needs nothing from the venv.
    escapee_python = "/usr/bin/python3" if os.access("/usr/bin/python3", os.X_OK) else PYTHON
    fake.write_text(_FAKE_FFMPEG.format(python=escapee_python, how=how, ffmpeg=real))
    fake.chmod(0o755)
    os.symlink(shutil.which("ffprobe") or "", tools / "ffprobe")
    if shutil.which("ffmpeg", path=str(tools)) != str(fake):
        raise pytest.fail.Exception(f"{tools} is on a noexec mount: run with an exec /tmp (--tmpfs /tmp:exec)")
    (work / "output").unlink()
    rate, frames = 16000, 16000
    header = b"RIFF" + (36 + frames * 2).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
    header += (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + rate.to_bytes(4, "little")
    header += (rate * 2).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    (work / "input").write_bytes(header + b"data" + (frames * 2).to_bytes(4, "little") + b"\0" * frames * 2)
    env = {**os.environ, "PATH": f"{tools}:/usr/bin:/bin"}
    done = subprocess.run(
        [sys.executable, "-c", _ESCAPE, str(work)], capture_output=True, text=True, timeout=120, env=env
    )
    assert done.returncode == 0, done.stderr
    report = json.loads(done.stdout.strip().splitlines()[-1])
    assert report["alive"] == [], "the process the tool left behind still runs"
    assert not report["evil_in_copy"] and not report["copy_changed"]
    assert report["copy_dir"].startswith("checked-") and abs(report["output_ms"] - 1000) < 50
    # The runner found it among its children (a child subreaper) and reaped it.
    assert "Killed 1 processes a media tool left running" in done.stderr, done.stderr


_ZOMBIES = """
import os, time
from pathlib import Path
from specivo_speech.media import runner, sandbox

sandbox.harden_process()
pid = os.fork()  # a child of the daemon's own session that is no tool (a library's)
if pid == 0:
    os._exit(0)
time.sleep(0.3)
state = lambda: Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[0]
before = state()
swept = runner.sweep_orphans()
print(before, os.path.exists(f"/proc/{pid}"), swept)
"""


def test_the_sweep_reaps_zombies_of_the_daemons_own_session() -> None:
    done = subprocess.run([sys.executable, "-c", _ZOMBIES], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["Z", "False", "0"]  # reaped, not counted as left behind


# -- the launcher's own checks -------------------------------------------------------------------


def test_a_launcher_whose_runner_is_gone_does_not_run_the_tool(work: Path) -> None:
    done = _launch(work, ["/bin/true"], sandbox="off", ppid=1)
    assert done.returncode == launcher.SETUP_FAILED
    assert done.stderr.startswith(launcher.MARKER) and "the runner is gone" in done.stderr


def test_required_without_landlock_does_not_run_the_tool(work: Path) -> None:
    if ABI >= 1:
        raise pytest.skip.Exception("this kernel has Landlock")
    done = _launch(work, ["/bin/true"], sandbox="required")
    assert done.returncode == launcher.SETUP_FAILED and "Landlock is not available" in done.stderr


def test_limits_above_the_hard_limit_are_clamped_not_skipped(work: Path) -> None:
    """The container caps RLIMIT_FSIZE below the requested value: the tool runs with the
    lower cap, not without one."""
    import resource

    def lower_hard_limit() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))

    config = {
        "ppid": os.getpid(),
        "sandbox": "off",
        "limits": {"memory": -1, "cpu": 20, "fsize": 10 * 1024 * 1024},
        "exec_dirs": [],
        "grants": [],
        "token": "t0",
    }
    code = "import resource; print(resource.getrlimit(resource.RLIMIT_FSIZE))"
    done = subprocess.run(
        [sys.executable, "-I", "-S", str(LAUNCHER), json.dumps(config), PYTHON, "-I", "-S", "-c", code],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=60,
        preexec_fn=lower_hard_limit,  # noqa: PLW1509 (a test, no threads at stake)
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "(4096, 4096)"


# -- the parent ----------------------------------------------------------------------------------


_READ_PARENT_ENVIRON = """
import os, subprocess, sys
{harden}
read = "import os; print(open(f'/proc/{{os.getppid()}}/environ', 'rb').read().count(b'PARENT_SECRET'))"
child = subprocess.run(
    [sys.executable, "-c", read],
    capture_output=True, text=True, env={{}},
)
print(child.returncode, child.stdout.strip(), "PermissionError" in child.stderr)
"""


def _read_parent_environ(harden: bool) -> str:
    code = _READ_PARENT_ENVIRON.format(
        harden="from specivo_speech.media import sandbox; sandbox.harden_process()" if harden else ""
    )
    env = {**os.environ, "PARENT_SECRET": "s3cret"}
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, env=env)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def test_a_child_reads_the_environment_of_an_ordinary_parent() -> None:
    """The control: without hardening, a process of the same user can."""
    assert _read_parent_environ(harden=False).split()[:2] == ["0", "1"]


def test_a_child_cannot_read_the_environment_of_a_hardened_parent() -> None:
    words = _read_parent_environ(harden=True).split()
    assert words[0] != "0" and words[-1] == "True"


# -- seccomp ---------------------------------------------------------------------------------------


def _needs_seccomp() -> None:
    if launcher.seccomp_arch() is None:
        raise pytest.skip.Exception("no seccomp filter for this machine")


@pytest.mark.parametrize(
    "code",
    [
        "import socket; socket.socket(socket.AF_INET, socket.SOCK_DGRAM)",  # UDP (DNS too)
        "import socket; socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)",
        "import socket; socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)",  # a Unix socket with a path
        "import socket; socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)",
        "import socket; socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0)",  # netlink
        "import socket; socket.socketpair()",
    ],
)
@pytest.mark.parametrize("sandbox", ["required", "best_effort"])
def test_the_tool_opens_no_socket_of_any_kind(work: Path, code: str, sandbox: str) -> None:
    _needs_landlock(4)
    _needs_seccomp()
    done = _python(work, code, sandbox=sandbox)
    assert done.returncode != 0 and "PermissionError" in done.stderr, done.stderr


def test_a_unix_socket_by_path_is_out_of_reach(work: Path, tmp_path: Path) -> None:
    """A listening Unix socket on a path the tool could name: no connection."""
    _needs_landlock(4)
    _needs_seccomp()
    path = str(tmp_path / "service.sock")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen(1)
        done = _python(work, f"import socket; s = socket.socket(socket.AF_UNIX); s.connect({path!r})")
    assert done.returncode != 0 and "PermissionError" in done.stderr, done.stderr


@pytest.mark.parametrize(
    "code",
    [
        "import os; os.fork()",
        "import os; os.posix_spawn('/bin/true', ['true'], {})",
        "import subprocess; subprocess.run(['/bin/true'])",
        "import os; os.kill(1, 0)",  # no signal to another process (even a probe)
        "import os; os.setpriority(os.PRIO_PROCESS, os.getppid(), 19)",
    ],
)
def test_the_tool_starts_no_process_and_touches_no_other(work: Path, code: str) -> None:
    _needs_landlock(4)
    _needs_seccomp()
    done = _python(work, code)
    assert done.returncode != 0 and ("PermissionError" in done.stderr or "OSError" in done.stderr), done.stderr


def test_the_tool_may_start_threads_and_signal_itself(work: Path) -> None:
    _needs_landlock(4)
    _needs_seccomp()
    code = """
    import os, signal, threading
    signal.signal(signal.SIGUSR1, lambda *a: print("signalled"))
    t = threading.Thread(target=lambda: print("thread"))
    t.start(); t.join()
    os.kill(os.getpid(), signal.SIGUSR1)
    """
    done = _python(work, code)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["thread", "signalled"]


def test_ffmpeg_decodes_with_threads_under_the_filter(work: Path) -> None:
    """The real decoder with two threads, through the runner, with the sandbox required."""
    _needs_landlock(4)
    _needs_seccomp()
    from specivo_speech.media import formats, runner

    if shutil.which("ffmpeg") is None:
        raise pytest.skip.Exception("no ffmpeg")
    source = _tone_wav(work / "tone.wav", secs=2)
    before = runner.sandbox_mode()
    runner.configure("required")
    try:
        limits = runner.ToolLimits(wall_secs=30, cpu_secs=30, memory_bytes=1024**3, output_bytes=16 * 1024 * 1024)
        call = runner.ToolCall(
            runner.Tool.FFMPEG,
            ["-threads", "2", "-i", runner.INPUT, "-vn", "-map", "0:a:0", "-ac", "1", "-f", "s16le", runner.PIPE_OUT],
            formats.FILE_PROBE,
            limits,
        )
        result = runner.run_media_tool(call, runner.ToolIO(work, input_path=source))
    finally:
        runner.configure(before)
    assert len(result.stdout) == 2 * 16000 * 2


def test_the_launcher_self_test_passes() -> None:
    """What the start-up check and ``doctor`` run: the sandbox is set up and the filter refuses."""
    _needs_landlock(4)
    _needs_seccomp()
    from specivo_speech.media import sandbox

    result = sandbox.self_test()
    assert result.ok, result.detail

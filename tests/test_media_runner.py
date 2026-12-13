"""The media tool runner: the only place that starts ffmpeg and ffprobe, and its rules.

Runs the real ffmpeg and ffprobe on synthetic files (no database).
"""

from __future__ import annotations

import ast
import io
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from specivo_speech.media import formats, runner
from specivo_speech.media.runner import (
    INPUT,
    OUTPUT,
    PIPE_IN,
    PIPE_OUT,
    Tool,
    ToolCall,
    ToolFailed,
    ToolIO,
    ToolLimits,
    ToolStopped,
    UnsafeInvocation,
    run_media_tool,
)
from tests import media_samples

SRC = Path(__file__).resolve().parents[1] / "src" / "specivo_speech"
MEDIA = SRC / "media"
# Modules that may start a process for something other than ffmpeg/ffprobe.
OTHER_PROCESSES: dict[Path, str] = {}

_SPAWNING_CALLS = {
    ("os", "system"),
    ("os", "popen"),
    ("os", "fork"),
    ("os", "forkpty"),
    ("asyncio", "create_subprocess_exec"),
    ("asyncio", "create_subprocess_shell"),
}
_SPAWNING_PREFIXES = ("exec", "spawn", "posix_spawn")
_PROCESS_MODULES = {"subprocess", "pty", "multiprocessing"}
# Attribute names that start a process on any object: an event loop's
# ``subprocess_exec``, a ctypes libc's ``posix_spawn``, ...
_SPAWNING_ATTRIBUTES = {
    "subprocess_exec",
    "subprocess_shell",
    "create_subprocess_exec",
    "create_subprocess_shell",
    "posix_spawn",
    "posix_spawnp",
    "execve",
    "execvp",
    "fork",
    "vfork",
}

LIMITS = ToolLimits(wall_secs=20, cpu_secs=20, memory_bytes=1024 * 1024 * 1024, output_bytes=50 * 1024 * 1024)


def _imports_a_process_module(call: ast.Call) -> bool:
    """``__import__("subprocess")``, ``importlib.import_module("pty")``, ..."""
    func = call.func
    name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
    if name not in ("__import__", "import_module"):
        return False
    first = call.args[0] if call.args else None
    return isinstance(first, ast.Constant) and str(first.value).split(".")[0] in _PROCESS_MODULES


def _problems(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"import {a.name}" for a in node.names if a.name.split(".")[0] in _PROCESS_MODULES]
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in _PROCESS_MODULES:
            found.append(f"from {node.module} import ...")
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            pair = (node.value.id, node.attr)
            if pair in _SPAWNING_CALLS or (node.value.id == "os" and node.attr.startswith(_SPAWNING_PREFIXES)):
                found.append(f"{pair[0]}.{pair[1]}")
            elif node.attr in _SPAWNING_ATTRIBUTES:
                found.append(f"{pair[0]}.{pair[1]}")
        elif isinstance(node, ast.Attribute) and node.attr in _SPAWNING_ATTRIBUTES:
            found.append(f"....{node.attr}")
        elif isinstance(node, ast.Call) and _imports_a_process_module(node):
            found.append("a dynamic import of a process module")
        elif isinstance(node, ast.Constant) and node.value in ("ffmpeg", "ffprobe"):
            found.append(f"the program name {node.value!r}")
    return found


def test_only_the_media_package_starts_ffmpeg_or_any_process() -> None:
    offenders = {}
    for path in SRC.rglob("*.py"):
        if MEDIA in path.parents:
            continue
        problems = _problems(path)
        if path in OTHER_PROCESSES:
            problems = [p for p in problems if p.startswith("the program name")]
        if problems:
            offenders[str(path.relative_to(SRC))] = problems
    assert offenders == {}


def test_the_check_would_catch_a_spawn(tmp_path: Path) -> None:
    sample = tmp_path / "x.py"
    sample.write_text("import subprocess\nimport os\nos.execv('a', [])\nsubprocess.run(['ffprobe'])\n")
    assert _problems(sample) == ["import subprocess", "os.execv", "the program name 'ffprobe'"]


@pytest.mark.parametrize(
    "code",
    [
        "loop.subprocess_exec(proto, 'x')",
        "asyncio.get_running_loop().subprocess_shell(proto, 'x')",
        "__import__('subprocess')",
        "importlib.import_module('subprocess.foo')",
        "ctypes.CDLL(None).posix_spawn",
        "libc.fork()",
    ],
)
def test_the_check_catches_indirect_spawns(tmp_path: Path, code: str) -> None:
    sample = tmp_path / "x.py"
    sample.write_text(code + "\n")
    assert _problems(sample) != []


# -- the rules -----------------------------------------------------------------------


@pytest.fixture
def work(tmp_path: Path) -> Path:
    directory = tmp_path / "job"
    directory.mkdir()
    return directory


def _probe(path: Path, work: Path, guard: formats.InputGuard = formats.FILE_PROBE, **kw):
    call = ToolCall(Tool.FFPROBE, ["-show_format", "-of", "json", "-i", INPUT], guard, LIMITS)
    return run_media_tool(call, ToolIO(workdir=work, input_path=path), **kw)


def test_a_file_in_the_working_directory_is_probed(work: Path) -> None:
    sample = media_samples.tone(work / "input", fmt="wav")
    assert b'"format_name": "wav"' in _probe(sample, work).stdout


@pytest.mark.parametrize(
    "args",
    [
        ["-i", INPUT, "/etc/passwd"],
        ["-i", INPUT, "-f", "wav", "file:///tmp/x"],
        ["-show_format", INPUT],
        ["-i", INPUT, "-i", INPUT],
        ["-encoders", "-version"],  # only one build query alone runs without an input
        ["-encoders", "-f", "null", "-"],
        ["-muxers", "-encoders"],
    ],
)
def test_templates_with_paths_urls_or_without_one_input_are_refused(work: Path, args: list) -> None:
    sample = media_samples.tone(work / "input")
    with pytest.raises(UnsafeInvocation):
        run_media_tool(ToolCall(Tool.FFPROBE, args, formats.FILE_PROBE, LIMITS), ToolIO(work, input_path=sample))


def test_only_ffmpeg_and_ffprobe_run(work: Path) -> None:
    with pytest.raises(UnsafeInvocation):
        run_media_tool(ToolCall("sh", ["-i", INPUT], formats.FILE_PROBE, LIMITS), ToolIO(work))  # ty: ignore[invalid-argument-type]


def test_an_input_outside_the_working_directory_is_refused(tmp_path: Path, work: Path) -> None:
    outside = media_samples.tone(tmp_path / "outside.wav")
    with pytest.raises(UnsafeInvocation, match="outside"):
        _probe(outside, work)
    link = work / "input"
    link.symlink_to(outside)
    with pytest.raises(UnsafeInvocation):
        _probe(link, work)


def test_an_output_outside_the_working_directory_is_refused(tmp_path: Path, work: Path) -> None:
    sample = media_samples.tone(work / "input")
    call = ToolCall(Tool.FFMPEG, ["-i", INPUT, "-f", "flac", OUTPUT], formats.FILE_DECODE, LIMITS)
    with pytest.raises(UnsafeInvocation, match="outside"):
        run_media_tool(call, ToolIO(work, input_path=sample, output_path=tmp_path / "out.flac"))
    assert not (tmp_path / "out.flac").exists()


def test_the_environment_is_scrubbed_and_the_guard_comes_before_the_input(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict = {}
    real = subprocess.Popen

    def spy(argv, **kw):
        seen.update(argv=argv, env=kw["env"], cwd=kw["cwd"], session=kw["start_new_session"])
        return real(argv, **kw)

    sample = media_samples.tone(work / "input")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "not-for-the-tool")
    monkeypatch.setattr(runner.subprocess, "Popen", spy)
    _probe(sample, work)
    assert set(seen["env"]) == {"PATH", "TMPDIR", "LC_ALL"} and seen["env"]["TMPDIR"] == str(work.resolve())
    assert seen["cwd"] == work.resolve() and seen["session"] is True
    argv = seen["argv"]
    i = argv.index("-i")
    assert argv[i - 6 : i] == [
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        ",".join(formats.FILE_DEMUXERS),
        "-codec_whitelist",
        ",".join(formats.AUDIO_DECODERS),
    ]
    assert argv[i + 1] == f"file:{(work / 'input').resolve()}"  # the protocol is named


def test_a_container_off_the_whitelist_is_refused_by_ffprobe_itself(tmp_path: Path, work: Path) -> None:
    """Even without the probe's own playlist check, the HLS demuxer is not allowed."""
    outside = media_samples.tone(tmp_path / "outside.wav")
    playlist = media_samples.hls_playlist(work / "list.m3u8", outside)
    with pytest.raises(ToolFailed) as info:
        _probe(playlist, work)
    assert info.value.reason == "exit" and "not on whitelist" in info.value.result.stderr


def test_the_protocol_whitelist_stops_network_reads(tmp_path: Path, work: Path) -> None:
    """With HLS allowed on purpose, the network segment is still refused by the protocol list."""
    playlist = work / "list.m3u8"
    playlist.write_text(f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\n{media_samples.NETWORK_URL}\n")
    guard = formats.InputGuard(protocols=("file",), demuxers=("hls",), decoders=None)
    with pytest.raises(ToolFailed) as info:
        _probe(playlist, work, guard)
    assert "not on whitelist" in info.value.result.stderr


def test_a_slow_run_is_killed_at_its_wall_clock_limit(work: Path) -> None:
    sample = media_samples.tone(work / "input", secs=30)
    limits = ToolLimits(wall_secs=0.5, cpu_secs=20, memory_bytes=0, output_bytes=1024)
    call = ToolCall(Tool.FFMPEG, ["-re", "-i", INPUT, "-f", "null", "-"], formats.FILE_DECODE, limits)
    started = time.monotonic()
    with pytest.raises(ToolFailed) as info:
        run_media_tool(call, ToolIO(work, input_path=sample))
    assert info.value.reason == "timeout" and time.monotonic() - started < 5
    assert runner.kill_all() == 0  # nothing left running


def test_a_stop_request_kills_the_tool(work: Path) -> None:
    sample = media_samples.tone(work / "input", secs=30)
    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    call = ToolCall(Tool.FFMPEG, ["-re", "-i", INPUT, "-f", "null", "-"], formats.FILE_DECODE, LIMITS)
    started = time.monotonic()
    with pytest.raises(ToolStopped):
        run_media_tool(call, ToolIO(work, input_path=sample), stop.is_set)
    assert time.monotonic() - started < 5


def test_kill_all_ends_every_running_tool(work: Path) -> None:
    sample = media_samples.tone(work / "input", secs=30)
    call = ToolCall(Tool.FFMPEG, ["-re", "-i", INPUT, "-f", "null", "-"], formats.FILE_DECODE, LIMITS)
    outcome: list[BaseException] = []

    def run() -> None:
        try:
            run_media_tool(call, ToolIO(work, input_path=sample))
        except BaseException as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 5
    while not runner._running and time.monotonic() < deadline:
        time.sleep(0.02)
    assert runner.kill_all() == 1
    thread.join(5)
    assert isinstance(outcome[0], ToolFailed) and outcome[0].reason == "signal"


def test_an_output_file_over_its_size_limit_is_cut_off(work: Path) -> None:
    sample = media_samples.tone(work / "input", secs=20)
    limits = ToolLimits(wall_secs=20, cpu_secs=20, memory_bytes=0, output_bytes=64 * 1024)
    call = ToolCall(Tool.FFMPEG, ["-i", INPUT, "-c:a", "pcm_s16le", "-f", "wav", OUTPUT], formats.FILE_DECODE, limits)
    with pytest.raises(ToolFailed) as info:
        run_media_tool(call, ToolIO(work, input_path=sample, output_path=work / "out.wav"))
    assert info.value.reason in ("output", "exit")  # SIGXFSZ, or ffmpeg's own write error
    assert (work / "out.wav").stat().st_size <= 64 * 1024


def test_standard_output_over_its_limit_is_cut_off(work: Path) -> None:
    data = media_samples.tone(work / "input", secs=10).read_bytes()
    limits = ToolLimits(wall_secs=20, cpu_secs=20, memory_bytes=0, output_bytes=4096)
    call = ToolCall(Tool.FFMPEG, ["-i", PIPE_IN, "-f", "s16le", PIPE_OUT], formats.PIPE_DECODE, limits)
    with pytest.raises(ToolFailed) as info:
        run_media_tool(call, ToolIO(work, stdin=data))
    assert info.value.reason == "output"


def test_standard_error_is_kept_only_up_to_its_limit(work: Path) -> None:
    (work / "input").write_bytes(os.urandom(200_000))
    limits = ToolLimits(wall_secs=20, cpu_secs=20, memory_bytes=0, output_bytes=1024, stderr_bytes=100)
    call = ToolCall(Tool.FFPROBE, ["-show_format", "-i", INPUT], formats.FILE_PROBE, limits)
    with pytest.raises(ToolFailed) as info:
        run_media_tool(call, ToolIO(work, input_path=work / "input"))
    assert 0 < len(info.value.result.stderr.encode()) <= 100


def test_a_gap_that_did_not_fit_in_memory_is_not_a_success() -> None:
    """ffmpeg says so once and exits with 0. The line is found past what is kept of standard
    error and across two reads."""
    limits = ToolLimits(wall_secs=20, cpu_secs=20, memory_bytes=0, output_bytes=1024, stderr_bytes=100)
    said = b"[SWR @ 0x1] Failed to compensate for timestamp delta of 1800.000000\n"
    for before in (0, 1000, runner._STREAM_CHUNK - 30):
        run = runner._Run(
            runner._Command(["/bin/true"], Path("/"), []), limits, runner.ToolIO(Path("/")), lambda: False
        )
        run._read_stderr(io.BytesIO(b"x" * before + said + b"y" * 1000))
        with pytest.raises(ToolFailed) as info:
            run._judge(None, runner.ToolResult(0, b"", "", 0.1))
        assert info.value.reason == "memory"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="macOS ignores the address space limit")
def test_a_gap_longer_than_the_memory_holds_is_refused(work: Path) -> None:
    from specivo_speech.media.timeline import GAP_FILL

    media_samples.gapped(work / "input", 2, 3600)
    args = ["-threads", "1", "-filter_threads", "1", "-i", INPUT, "-af", GAP_FILL, "-f", "flac", OUTPUT]
    (work / "out.flac").touch()
    with pytest.raises(ToolFailed) as info:
        run_media_tool(
            ToolCall(Tool.FFMPEG, args, formats.FILE_DECODE, LIMITS),
            ToolIO(work, input_path=work / "input", output_path=work / "out.flac"),
        )
    assert info.value.reason == "memory", info.value.result.stderr
    assert info.value.result.returncode == 0


def test_pipe_mode_reads_stdin_and_writes_stdout(work: Path) -> None:
    data = media_samples.tone(work / "input", secs=1).read_bytes()
    call = ToolCall(
        Tool.FFMPEG, ["-i", PIPE_IN, "-ac", "1", "-ar", "16000", "-f", "s16le", PIPE_OUT], formats.PIPE_DECODE, LIMITS
    )
    result = run_media_tool(call, ToolIO(work, stdin=data))
    assert len(result.stdout) == 32000
    assert sorted(p.name for p in work.iterdir()) == ["input"]  # nothing written


def test_standard_input_is_given_exactly_for_pipe_templates(work: Path) -> None:
    call = ToolCall(Tool.FFMPEG, ["-i", PIPE_IN, "-f", "s16le", PIPE_OUT], formats.PIPE_DECODE, LIMITS)
    with pytest.raises(UnsafeInvocation):
        run_media_tool(call, ToolIO(work))


# -- classification ----------------------------------------------------------------------


def _judged(code: int, stderr: str = "", cpu: float = 0.0, cpu_limit: int = 10) -> str:
    limits = ToolLimits(wall_secs=10, cpu_secs=cpu_limit, memory_bytes=0, output_bytes=1024)
    run = runner._Run(runner._Command(["/bin/true"], Path("/"), []), limits, runner.ToolIO(Path("/")), lambda: False)
    result = runner.ToolResult(returncode=code, stdout=b"", stderr=stderr, seconds=1.0, cpu_secs=cpu)
    with pytest.raises(ToolFailed) as info:
        run._judge(None, result)
    return info.value.reason


@pytest.mark.parametrize(
    ("code", "stderr", "cpu", "reason"),
    [
        (1, "Invalid data found when processing input", 0.1, "exit"),
        (-signal.SIGSEGV, "", 0.1, "crash"),
        (-signal.SIGABRT, "", 0.1, "crash"),
        (-signal.SIGBUS, "", 0.1, "crash"),
        (-signal.SIGILL, "", 0.1, "crash"),
        (-signal.SIGFPE, "", 0.1, "crash"),
        (-signal.SIGKILL, "", 0.1, "signal"),  # killed from outside: retried
        (-signal.SIGKILL, "", 10.5, "cpu"),  # the hard CPU limit
        (-signal.SIGXCPU, "", 10.0, "cpu"),
        (255, "", 10.0, "cpu"),  # ffmpeg exits 255 on SIGXCPU
        (255, "", 0.2, "exit"),
        (-signal.SIGXFSZ, "", 0.1, "output"),
        (1, "Error: Cannot allocate memory", 0.1, "memory"),
        (-signal.SIGKILL, "av_malloc failed: Cannot allocate memory", 0.1, "memory"),
        # A crash signal is never hidden by the tool's own words.
        (-signal.SIGSEGV, "av_malloc failed: Cannot allocate memory", 0.1, "crash"),
        (-signal.SIGABRT, "Cannot allocate memory", 0.1, "crash"),
    ],
)
def test_how_a_failed_run_is_classified(code: int, stderr: str, cpu: float, reason: str) -> None:
    assert _judged(code, stderr, cpu) == reason


def test_a_launcher_that_could_not_set_up_is_a_sandbox_failure() -> None:
    from specivo_speech.media import launcher

    limits = ToolLimits(wall_secs=10, cpu_secs=10, memory_bytes=0, output_bytes=1024)
    run = runner._Run(runner._Command(["/bin/true"], Path("/"), []), limits, runner.ToolIO(Path("/")), lambda: False)
    result = runner.ToolResult(125, b"", f"{launcher.MARKER}{run.token} Landlock is not available\n", 0.1)
    with pytest.raises(runner.SandboxFailed, match="Landlock is not available"):
        run._judge(None, result)


def test_a_tool_cannot_fake_the_launchers_failure_line() -> None:
    """Exit 125 with the marker but without the run's token is the tool's own exit."""
    from specivo_speech.media import launcher

    limits = ToolLimits(wall_secs=10, cpu_secs=10, memory_bytes=0, output_bytes=1024)
    run = runner._Run(runner._Command(["/bin/true"], Path("/"), []), limits, runner.ToolIO(Path("/")), lambda: False)
    other = runner._Run(runner._Command(["/bin/true"], Path("/"), []), limits, runner.ToolIO(Path("/")), lambda: False)
    assert run.token != other.token and len(run.token) >= 16
    for line in (f"{launcher.MARKER} Landlock is not available\n", f"{launcher.MARKER}{other.token} x\n"):
        with pytest.raises(ToolFailed) as info:
            run._judge(None, runner.ToolResult(125, b"", line, 0.1))
        assert info.value.reason == "exit"


def test_the_cpu_limit_stops_a_busy_tool(work: Path) -> None:
    """A decode with a 1 s CPU limit and a 30 s input at full speed, many times over."""
    sample = media_samples.tone(work / "input", secs=1)
    limits = ToolLimits(wall_secs=30, cpu_secs=1, memory_bytes=0, output_bytes=1024)
    template = ["-stream_loop", "-1", "-i", INPUT, "-af", "aresample=96000,aresample=8000", "-f", "null", "-"]
    with pytest.raises(ToolFailed) as info:
        run_media_tool(ToolCall(Tool.FFMPEG, template, formats.FILE_DECODE, limits), ToolIO(work, input_path=sample))
    assert info.value.reason == "cpu"
    assert info.value.result.cpu_secs >= 0.9


def test_the_launcher_passes_the_runner_pid_and_the_sandbox_mode(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}
    real = subprocess.Popen

    def spy(argv, **kw):
        seen["argv"] = argv
        return real(argv, **kw)

    sample = media_samples.tone(work / "input")
    monkeypatch.setattr(runner.subprocess, "Popen", spy)
    monkeypatch.setattr(runner, "_sandbox_mode", "required")
    import json
    import sys

    if not sys.platform.startswith("linux"):
        monkeypatch.setattr(runner, "_sandbox_mode", "off")
    _probe(sample, work)
    config = json.loads(seen["argv"][4])
    assert seen["argv"][:4] == [sys.executable, "-I", "-S", str(runner._LAUNCHER)]
    assert config["ppid"] == os.getpid() and config["grants"] == [[str(sample.resolve()), "read"]]
    assert "/usr" in config["exec_dirs"] and str(work) not in config["exec_dirs"]
    assert len(config["token"]) == 16


def _launch_config(monkeypatch: pytest.MonkeyPatch, call: ToolCall, io: ToolIO) -> dict:
    import json

    seen: dict = {}
    real = subprocess.Popen

    def spy(argv, **kw):
        seen["config"] = json.loads(argv[4])
        return real(argv, **kw)

    monkeypatch.setattr(runner.subprocess, "Popen", spy)
    run_media_tool(call, io)
    return seen["config"]


def test_a_conversion_may_write_only_the_output_file_the_runner_created(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = media_samples.tone(work / "input")
    output = work / "out.wav"
    created: list[bool] = []
    real_grants = runner._grants

    def spy(args, paths, **kw):
        grants = real_grants(args, paths, **kw)
        created.append(output.is_file() and output.stat().st_size == 0 and output.stat().st_mode & 0o777 == 0o600)
        return grants

    monkeypatch.setattr(runner, "_grants", spy)
    call = ToolCall(Tool.FFMPEG, ["-i", INPUT, "-f", "wav", OUTPUT], formats.FILE_DECODE, LIMITS)
    config = _launch_config(monkeypatch, call, ToolIO(work, input_path=sample, output_path=output))
    assert created == [True]  # before the tool started
    assert config["grants"] == [[str(sample.resolve()), "read"], [str(output.resolve()), "write"]]
    assert output.stat().st_size > 0


def test_a_call_that_rereads_its_output_may_read_that_one_file_back(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The M4A muxer's ``+faststart`` reads its own output back: that file gets read and
    write, nothing else changes."""
    sample = media_samples.tone(work / "input")
    output = work / "out.m4a"
    args = ["-i", INPUT, "-c:a", "aac", "-movflags", "+faststart", "-f", "mp4", OUTPUT]
    call = ToolCall(Tool.FFMPEG, args, formats.FILE_DECODE, LIMITS, rereads_output=True)
    config = _launch_config(monkeypatch, call, ToolIO(work, input_path=sample, output_path=output))
    assert config["grants"] == [[str(sample.resolve()), "read"], [str(output.resolve()), "readwrite"]]
    assert output.stat().st_size > 0


def test_a_pipe_run_touches_no_file(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = media_samples.tone(work / "input").read_bytes()
    call = ToolCall(Tool.FFMPEG, ["-i", PIPE_IN, "-f", "s16le", PIPE_OUT], formats.PIPE_DECODE, LIMITS)
    assert _launch_config(monkeypatch, call, ToolIO(work, stdin=data))["grants"] == []


def test_the_runner_runs_landlock_required_on_linux_until_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "_LINUX", True)
    assert runner._default_mode() == "required"
    monkeypatch.setattr(runner, "_LINUX", False)
    assert runner._default_mode() == "off"


# -- the output is taken, not trusted --------------------------------------------------------


def test_take_output_copies_a_regular_file_into_a_new_directory(tmp_path: Path) -> None:
    out = tmp_path / "tool" / "recognition.flac"
    out.parent.mkdir()
    out.write_bytes(b"x" * 1000)
    target = tmp_path / "checked"
    target.mkdir()
    copy = runner.take_output(out, target, max_bytes=1000)
    assert copy == target / "recognition.flac" and copy.read_bytes() == b"x" * 1000
    assert copy.stat().st_mode & 0o777 == 0o600


def test_take_output_follows_no_link_and_takes_no_special_file(tmp_path: Path) -> None:
    target = tmp_path / "checked"
    target.mkdir()
    secret = tmp_path / "secret"
    secret.write_bytes(b"another tenant's audio")
    link = tmp_path / "link.flac"
    link.symlink_to(secret)
    with pytest.raises(UnsafeInvocation):
        runner.take_output(link, target, max_bytes=1000)
    fifo = tmp_path / "fifo.flac"
    os.mkfifo(fifo)
    with pytest.raises(UnsafeInvocation):
        runner.take_output(fifo, target, max_bytes=1000)
    assert list(target.iterdir()) == []


def test_take_output_refuses_a_file_over_the_size_limit(tmp_path: Path) -> None:
    out = tmp_path / "big.flac"
    out.write_bytes(b"x" * 1001)
    target = tmp_path / "checked"
    target.mkdir()
    with pytest.raises(UnsafeInvocation):
        runner.take_output(out, target, max_bytes=1000)


def test_the_watch_looks_often_at_first_then_every_tick() -> None:
    """A short run (a realtime decode takes a few ms) is noticed within milliseconds, not
    after a whole tick; a long one is polled at the tick."""
    from itertools import islice

    waits = list(islice(runner._waits(), 60))
    assert max(waits[:50]) <= 0.002 and sum(waits[:50]) <= 0.1
    assert waits == sorted(waits) and waits[-1] == runner._TICK_SECS


def test_the_sweep_never_blocks_on_a_killed_process_that_does_not_die(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A leftover stuck in uninterruptible sleep (a hung file system) survives SIGKILL for a
    while: the sweep waits with WNOHANG until its deadline, logs it and returns, instead of
    blocking the job's thread in ``waitpid``."""
    killed: list[int] = []
    waits: list[tuple[int, int]] = []

    def waitpid(pid: int, options: int) -> tuple[int, int]:
        waits.append((pid, options))
        return (0, 0)  # still there

    monkeypatch.setattr(runner, "_LINUX", True)
    monkeypatch.setattr(runner, "_REAP_DEADLINE_SECS", 0.2)
    monkeypatch.setattr(runner, "_reap_own_zombies", lambda own: None)
    monkeypatch.setattr(runner, "_children", lambda: [4242])
    monkeypatch.setattr(runner, "_session", lambda pid: 99)
    monkeypatch.setattr(runner.os, "getsid", lambda pid: 1)
    monkeypatch.setattr(runner.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(runner.os, "waitpid", waitpid)
    started = time.monotonic()
    with caplog.at_level("ERROR", logger="media.runner"):
        assert runner.sweep_orphans() == 1
    assert time.monotonic() - started < 2
    assert killed == [4242] and waits and all(options == os.WNOHANG for _, options in waits)
    assert "did not die after SIGKILL" in caplog.text


def test_the_sweep_reaps_killed_processes_as_soon_as_they_die(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter([(0, 0), (0, 0), (4242, 9)])
    monkeypatch.setattr(runner.os, "waitpid", lambda pid, options: next(answers))
    assert runner._reap_killed([4242], time.monotonic() + 5) == []

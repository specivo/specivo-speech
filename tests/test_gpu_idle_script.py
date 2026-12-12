"""The host script of the GPU machine (``deploy/gpu-vm/systemd/run-gpu-daemon.sh``), run with a
fake ``docker`` on PATH: only a real idle exit writes the marker that starts the host's idle
action, and every other exit ends the script with the container's own code."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "gpu-vm" / "systemd" / "run-gpu-daemon.sh"

# Every docker call the script makes; ``wait`` prints the container's exit code, ``inspect``
# the environment the container was made with.
FAKE_DOCKER = """#!/bin/sh
case "$1" in
  compose)
    case "$2" in
      up) exit 0 ;;
      ps) echo fake-container-id ;;
    esac ;;
  wait) echo "$FAKE_EXIT_CODE" ;;
  inspect) printf 'PATH=/usr/bin\\nIDLE_EXIT_CODE=%s\\n' "$FAKE_IDLE_EXIT_CODE" ;;
  *) echo "unexpected docker call: $*" >&2; exit 9 ;;
esac
"""


@pytest.fixture
def fake_docker(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    return bin_dir


def _run(tmp_path: Path, fake_bin: Path, exit_code: int, idle_code: str) -> tuple[int, bool]:
    marker = tmp_path / "speech-gpu-idle"
    env = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "FAKE_EXIT_CODE": str(exit_code),
        "FAKE_IDLE_EXIT_CODE": idle_code,
        "SPEECH_GPU_IDLE_MARKER": str(marker),
    }
    result = subprocess.run(["sh", str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    return result.returncode, marker.exists()


def test_a_real_idle_exit_writes_the_marker_and_ends_successfully(tmp_path: Path, fake_docker: Path) -> None:
    assert _run(tmp_path, fake_docker, exit_code=99, idle_code="99") == (0, True)


def test_a_plain_exit_with_the_idle_code_configured_is_a_stop(tmp_path: Path, fake_docker: Path) -> None:
    # A stop or a redeploy: exit code 0 and no marker.
    assert _run(tmp_path, fake_docker, exit_code=0, idle_code="99") == (0, False)


def test_a_stop_of_the_daemon_with_the_idle_code_mismatched_is_not_idle(tmp_path: Path, fake_docker: Path) -> None:
    # 143 is what SIGTERM leaves behind: not the idle code, so the unit reports it as it is.
    assert _run(tmp_path, fake_docker, exit_code=143, idle_code="99") == (143, False)


def test_a_failure_is_passed_on_without_a_marker(tmp_path: Path, fake_docker: Path) -> None:
    assert _run(tmp_path, fake_docker, exit_code=1, idle_code="99") == (1, False)


def test_with_idle_exit_code_zero_no_exit_is_idle(tmp_path: Path, fake_docker: Path) -> None:
    # IDLE_EXIT_CODE 0 is the plain exit: the code alone says nothing, so nothing is marked.
    assert _run(tmp_path, fake_docker, exit_code=0, idle_code="0") == (0, False)


def _run_with_stderr(tmp_path: Path, fake_bin: Path, exit_code: int, idle_code: str) -> tuple[int, str]:
    env = {
        **os.environ,
        "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        "FAKE_EXIT_CODE": str(exit_code),
        "FAKE_IDLE_EXIT_CODE": idle_code,
        "SPEECH_GPU_IDLE_MARKER": str(tmp_path / "speech-gpu-idle"),
    }
    result = subprocess.run(["sh", str(SCRIPT)], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    return result.returncode, result.stderr


@pytest.mark.parametrize("idle_code", ["0", ""])
def test_an_idle_code_of_zero_or_none_is_warned_about(tmp_path: Path, fake_docker: Path, idle_code: str) -> None:
    """With no usable code the host action can never run: the script says so on every run."""
    code, stderr = _run_with_stderr(tmp_path, fake_docker, exit_code=0, idle_code=idle_code)
    assert code == 0
    assert "IDLE_EXIT_CODE is 0 or unset" in stderr


def test_a_usable_idle_code_is_not_warned_about(tmp_path: Path, fake_docker: Path) -> None:
    _, stderr = _run_with_stderr(tmp_path, fake_docker, exit_code=99, idle_code="99")
    assert "IDLE_EXIT_CODE" not in stderr

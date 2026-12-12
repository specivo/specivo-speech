"""scripts/compose_smoke.py against a fake `docker` on PATH: the signal path, the cleanup that
checks what is left, and a missing Docker. The run's own steps are not simulated (they need a
real stack); the real runs are the release check.

The script passes only Docker's own variables to the docker it runs, so the fake reads its
settings from a file next to itself and writes its calls to a file next to itself."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "compose_smoke.py"

FAKE_DOCKER = """#!__PYTHON__
import json, os, shutil, sys, time
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "config.json")) as handle:
    cfg = json.load(handle)
argv = sys.argv[1:]
with open(os.path.join(here, "calls.log"), "a") as log:
    log.write(json.dumps(argv) + "\\n")


def out(text=""):
    sys.stdout.write(text)
    sys.exit(0)


def fail(text, code=1):
    sys.stderr.write(text)
    sys.exit(code)


if argv[:2] == ["image", "inspect"]:
    out()
if argv[0] == "run":
    if "rm -rf" in " ".join(argv):
        mount = argv[argv.index("-v") + 1].split(":")[0]
        for name in os.listdir(mount):
            path = os.path.join(mount, name)
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
    out()
if argv[0] == "network":
    if argv[1] == "rm" and cfg.get("network_rm") == "not-found":
        fail(f"Error response from daemon: network {argv[2]} not found\\n")
    if argv[1] == "rm" and cfg.get("network_rm") == "in-use":
        fail(f"Error response from daemon: network {argv[2]} has active endpoints\\n")
    out()
if argv[:2] == ["ps", "-aq"]:
    out("deadbeef\\n" if cfg.get("left_container") else "")
if argv[:2] == ["image", "ls"]:
    if cfg.get("image_list_fail"):
        fail("Cannot connect to the Docker daemon\\n")
    out()
if argv[0] == "compose":
    rest = argv[1:]
    while rest and rest[0] in ("-p", "--project-directory", "-f", "--profile"):
        rest = rest[2:]
    sub = rest[0]
    if sub == "run" and "models" in rest and cfg.get("hang_at_models"):
        time.sleep(60)
    if sub == "run" and "keys" in rest:
        out("ssk_fake_key_for_the_test\\n")
    if sub == "down" and cfg.get("slow_down"):
        time.sleep(2)
    out()
out()
"""


@dataclass
class Fake:
    bin_dir: Path

    @property
    def calls_file(self) -> Path:
        return self.bin_dir / "calls.log"

    def configure(self, **settings: object) -> None:
        (self.bin_dir / "config.json").write_text(json.dumps(settings))

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    def has(self, *words: str) -> bool:
        return any(all(word in call for word in words) for call in self.calls())

    def wait_for(self, *words: str, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while not self.has(*words):
            if time.monotonic() > deadline:
                raise AssertionError(f"no docker call with {words}")
            time.sleep(0.05)


@pytest.fixture
def fake(tmp_path: Path) -> Fake:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER.replace("__PYTHON__", sys.executable))
    docker.chmod(0o755)
    fake = Fake(bin_dir)
    fake.configure()
    fake.calls_file.write_text("")
    return fake


@pytest.fixture
def env(fake: Fake, tmp_path: Path) -> dict[str, str]:
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    return {"PATH": str(fake.bin_dir), "TMPDIR": str(scratch), "HOME": str(tmp_path)}


def _start(env: dict[str, str], *args: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(SCRIPT), "cpu-server", *args],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_sigterm_takes_the_ctrl_c_path_and_cleans_up(fake: Fake, env: dict[str, str]) -> None:
    fake.configure(hang_at_models=True)
    process = _start(env)
    assert process.stdout is not None
    first = process.stdout.readline()  # the run names its project before anything else
    assert first.startswith("project speech-smoke-") and "(cpu-server)" in first
    fake.wait_for("run", "models")
    process.send_signal(signal.SIGTERM)
    out, err = process.communicate(timeout=60)
    assert process.returncode == 130, err
    assert fake.has("down", "-v"), "the stack goes down with its volumes"
    assert fake.has("network", "rm"), "the run's network is removed"
    assert "CLEANUP FAILED" not in err
    assert "removed: project" in out


def test_a_second_signal_does_not_abort_the_cleanup(fake: Fake, env: dict[str, str]) -> None:
    fake.configure(hang_at_models=True, slow_down=True)
    process = _start(env)
    assert process.stdout is not None
    process.stdout.readline()
    fake.wait_for("run", "models")
    process.send_signal(signal.SIGTERM)
    fake.wait_for("down", "-v")  # the cleanup is running now
    process.send_signal(signal.SIGINT)  # ignored while the cleanup runs
    _, err = process.communicate(timeout=60)
    assert process.returncode == 130, err
    calls = fake.calls()
    down = next(i for i, call in enumerate(calls) if "down" in call)
    assert any("network" in call and "rm" in call for call in calls[down:]), "the cleanup finished"
    assert "CLEANUP FAILED" not in err


@pytest.mark.parametrize(
    ("mode", "clean"),
    [
        ("not-found", True),  # an already missing network is fine
        ("in-use", False),  # a network that cannot be removed is reported
    ],
)
def test_a_network_that_is_not_removed_is_reported(fake: Fake, env: dict[str, str], mode: str, clean: bool) -> None:
    fake.configure(network_rm=mode)
    process = _start(env, "--fail-at", "key")  # the forced failure is the run's own failure
    _, err = process.communicate(timeout=60)
    assert process.returncode == 1, err
    assert ("CLEANUP FAILED" not in err) is clean, err
    if not clean:
        assert "network speech-smoke-" in err and "not removed" in err


def test_containers_left_behind_are_reported(fake: Fake, env: dict[str, str]) -> None:
    fake.configure(left_container=True)
    process = _start(env, "--fail-at", "key")
    _, err = process.communicate(timeout=60)
    assert process.returncode == 1
    assert "containers of project" in err and "still exist" in err


def test_a_failing_listing_is_not_taken_as_empty(fake: Fake, env: dict[str, str]) -> None:
    fake.configure(image_list_fail=True)
    process = _start(env, "--fail-at", "key")
    _, err = process.communicate(timeout=60)
    assert process.returncode == 1
    assert "listing the images failed" in err


def test_missing_docker_exits_2_and_creates_nothing(tmp_path: Path) -> None:
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    empty_path = tmp_path / "empty-bin"
    empty_path.mkdir()
    env = {"PATH": str(empty_path), "TMPDIR": str(scratch), "HOME": str(tmp_path)}
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "cpu-server"], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 2, result.stderr
    assert "docker is not on PATH" in result.stderr
    assert not list(scratch.glob("speech-smoke-*")), "no scratch directory is left"


def test_the_helper_image_is_pinned() -> None:
    text = SCRIPT.read_text()
    assert '"alpine"' not in text and "alpine:latest" not in text
    assert 'ALPINE = "alpine:3.25.0@sha256:' in text

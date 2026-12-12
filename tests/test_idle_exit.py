"""Idle exit of a worker (``IDLE_EXIT_AFTER_SECS``) and the memory limit of a systemd unit."""

from __future__ import annotations

import threading
import uuid
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.core.settings import ConfigurationError, DaemonSettings
from specivo_speech.engines import memory
from specivo_speech.queue.config import QueueConfig
from specivo_speech.workers import daemon as daemon_module
from specivo_speech.workers.daemon import Worker


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(daemon_module.time, "monotonic", fake)
    return fake


def _worker(monkeypatch: pytest.MonkeyPatch, idle_exit_secs: float, jobs: list[Any], idle_exit_code: int = 0) -> Worker:
    """A worker that finds the queued ``jobs`` one by one, then nothing; no database."""
    monkeypatch.setattr(daemon_module.claims, "claim", lambda *a, **k: jobs.pop(0) if jobs else None)
    monkeypatch.setattr(Worker, "idle", lambda self: None)
    monkeypatch.setattr(Worker, "work_on", lambda self, job, shutdown=None: None)
    worker = Worker(
        worker_id=uuid.uuid4(),
        manager=None,
        blobs=object(),  # ty: ignore[invalid-argument-type]
        config=QueueConfig(poll_secs=0.01),
        idle_exit_secs=idle_exit_secs,
        idle_exit_code=idle_exit_code,
    )
    monkeypatch.setattr(worker.waiter, "wait", lambda *a, **k: None)
    return worker


def test_a_worker_exits_after_the_idle_time(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    stop = threading.Event()
    worker = _worker(monkeypatch, 300, [])
    worker.last_active = clock.now
    clock.now += 299
    worker.round(stop)
    assert not stop.is_set(), "299 s of 300"
    clock.now += 1
    worker.round(stop)
    assert stop.is_set()


def test_a_job_restarts_the_idle_time(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    stop = threading.Event()
    worker = _worker(monkeypatch, 300, [object()])
    worker.last_active = clock.now
    clock.now += 280
    assert worker.round(stop) is True  # a job
    clock.now += 280
    worker.round(stop)
    assert not stop.is_set(), "280 s since the job"
    clock.now += 20
    worker.round(stop)
    assert stop.is_set()


def test_a_real_idle_exit_ends_with_the_idle_exit_code(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    stop = threading.Event()
    worker = _worker(monkeypatch, 300, [], idle_exit_code=99)
    worker.last_active = clock.now
    worker.round(stop)
    assert worker.exit_code == 0, "not yet idle"
    clock.now += 300
    worker.round(stop)
    assert stop.is_set() and worker.exit_code == 99


def test_a_stop_without_idleness_keeps_exit_code_zero(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    stop = threading.Event()
    worker = _worker(monkeypatch, 300, [], idle_exit_code=99)
    worker.last_active = clock.now
    stop.set()  # a stop signal or a redeploy: the loop ends, nobody went idle
    worker.round(stop)
    assert not worker.idled and worker.exit_code == 0


@pytest.mark.parametrize("code", [0, 3, 99, 124])
def test_idle_exit_code_accepts_the_plain_and_the_free_codes(code: int) -> None:
    assert DaemonSettings(IDLE_EXIT_CODE=code).idle_exit_code == code


@pytest.mark.parametrize("code", [-1, 1, 2, 125, 126, 127, 128, 137, 255, 256])
def test_idle_exit_code_refuses_codes_with_a_meaning(code: int) -> None:
    with pytest.raises(ConfigurationError, match="IDLE_EXIT_CODE"):
        DaemonSettings(IDLE_EXIT_CODE=code)


def test_zero_never_exits(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> None:
    stop = threading.Event()
    worker = _worker(monkeypatch, 0, [])
    clock.now += 10**7
    worker.round(stop)
    assert not stop.is_set()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_the_limit_of_a_systemd_unit_is_found_through_the_process_cgroup(tmp_path: Path) -> None:
    root = tmp_path / "cgroup"
    proc = _write(tmp_path / "proc_cgroup", "0::/system.slice/speech.service\n")
    assert memory.own_cgroup_files(proc, root) == [
        root / "system.slice" / "speech.service" / "memory.max",
        root / "system.slice" / "memory.max",
    ]
    _write(root / "system.slice" / "speech.service" / "memory.max", "max\n")
    _write(root / "system.slice" / "memory.max", str(6 * 1024**3))
    files = tuple(memory.own_cgroup_files(proc, root))
    assert memory.memory_limit(files, host_mb=32768) == memory.MemoryLimit(6144, "cgroup"), "a limit on the slice"
    _write(root / "system.slice" / "speech.service" / "memory.max", str(2 * 1024**3))
    assert memory.memory_limit(files, host_mb=32768) == memory.MemoryLimit(2048, "cgroup"), "the smallest counts"


def test_a_container_in_its_own_cgroup_namespace_reads_the_root(tmp_path: Path) -> None:
    proc = _write(tmp_path / "proc_cgroup", "0::/\n")
    assert memory.own_cgroup_files(proc, tmp_path) == []
    assert memory.own_cgroup_files(tmp_path / "missing", tmp_path) == []


def test_cgroup_v1_memory_controller(tmp_path: Path) -> None:
    proc = _write(tmp_path / "proc_cgroup", "12:cpu,cpuacct:/a\n4:memory:/system.slice/x.service\n")
    assert memory.own_cgroup_files(proc, tmp_path) == [
        tmp_path / "memory" / "system.slice" / "x.service" / "memory.limit_in_bytes",
        tmp_path / "memory" / "system.slice" / "memory.limit_in_bytes",
    ]


def test_a_path_outside_the_cgroup_namespace_is_not_read(tmp_path: Path) -> None:
    proc = _write(tmp_path / "proc_cgroup", "0::/../../other.slice\n")
    assert memory.own_cgroup_files(proc, tmp_path) == []

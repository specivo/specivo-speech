"""What a media daemon finds out about its ffmpeg at start, and where it records it."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from specivo_speech.blob import scratch
from specivo_speech.core.conversions import ENCODERS, MUXERS, no_muxer
from specivo_speech.core.settings import DaemonSettings
from specivo_speech.media import encoders, runner
from specivo_speech.queue.config import QueueConfig
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import workers
from specivo_speech.workers import daemon_main
from tests.conftest import Tenant

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]

MEDIA = QueueConfig(pools=("media",))


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The deployment's ``SCRATCH_DIR``, with the settings of a media daemon."""
    directory = tmp_path / "scratch"
    for name, value in {
        "ENVIRONMENT": "development",
        "SCRATCH_DIR": str(directory),
        "WORKER_POOLS": "media",
        "MIGRATE_ON_START": "false",
    }.items():
        monkeypatch.setenv(name, value)
    return directory


def _recorded(worker_id: uuid.UUID) -> list[str] | None:
    with begin() as conn:
        return next(w for w in workers.list_live(conn, 60) if w.id == worker_id).encoders


def _start(monkeypatch: pytest.MonkeyPatch) -> daemon_main.Registered:
    """The daemon's own start, up to its loops."""
    served: list[daemon_main.Registered] = []
    monkeypatch.setattr(daemon_main, "_harden", lambda settings, config: None)
    monkeypatch.setattr(daemon_main, "_serve", lambda settings, me: served.append(me))
    daemon_main._run()
    return served[0]


def test_a_media_daemon_records_what_its_ffmpeg_has(north: Tenant, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    me = _start(monkeypatch)
    recorded = _recorded(me.worker_id)
    assert recorded is not None and "flac" in recorded
    assert set(recorded) == me.encoders  # what the worker itself goes by
    assert set(recorded) <= ENCODERS | {no_muxer(m) for m in MUXERS}


def test_what_the_daemon_found_is_what_it_records(
    north: Tenant, base: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(encoders, "available", lambda workdir: frozenset({"flac", "libopus", no_muxer("webm")}))
    assert _recorded(_start(monkeypatch).worker_id) == ["-webm", "flac", "libopus"]
    assert "are refused: playback, playback-aac" in caplog.text


def test_a_daemon_without_the_media_pool_records_nothing(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(encoders, "available", lambda workdir: pytest.fail("not asked"))
    assert daemon_main._encoders(DaemonSettings(), QueueConfig(pools=("inference",))) is None


def test_the_tool_runs_in_the_scratch_directory_and_leaves_nothing(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ran_in: list[Path] = []
    real = encoders.available

    def seen(workdir: Path) -> frozenset[str]:
        ran_in.append(workdir)
        return real(workdir)

    monkeypatch.setattr(encoders, "available", seen)
    monkeypatch.setattr("tempfile.tempdir", "/nonexistent")  # no use of the system's
    assert "flac" in (daemon_main._encoders(DaemonSettings(), MEDIA) or ())
    assert [d.parent for d in ran_in] == [base]
    assert list(base.iterdir()) == []


def test_a_directory_left_by_a_killed_start_goes_with_the_next(base: Path) -> None:
    """It is named like a worker's, of a worker nobody knows."""
    left = scratch.worker_dir(base, uuid.uuid4())
    assert scratch.remove_stale(base, live=()) == 1
    assert not left.exists()


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (
            runner.ToolFailed(runner.RunResult.EXIT, runner.ToolResult(127, b"", "", 0.1)),
            "ToolFailed: exit (exit 127)",
        ),
        (runner.SandboxFailed("specivo-launcher: no Landlock"), "SandboxFailed: specivo-launcher: no Landlock"),
    ],
)
def test_a_failed_check_is_logged_with_its_reason_and_recorded_as_unknown(
    north: Tenant,
    base: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    reason: str,
) -> None:
    def fails(workdir: Path) -> frozenset[str]:
        raise error

    monkeypatch.setattr(encoders, "available", fails)
    assert _recorded(_start(monkeypatch).worker_id) is None
    assert reason in caplog.text and str(base) in caplog.text
    assert list(base.iterdir()) == []


def test_a_scratch_directory_that_cannot_be_written_is_the_reason(base: Path, caplog: pytest.LogCaptureFixture) -> None:
    base.write_text("a file in its place")
    assert daemon_main._encoders(DaemonSettings(), MEDIA) is None
    assert "ENOTDIR" in caplog.text or "EEXIST" in caplog.text

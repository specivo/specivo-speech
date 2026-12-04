"""MEDIA_SANDBOX against the kernel's Landlock ABI, with the ABI mocked (any platform)."""

from __future__ import annotations

import logging
import os

import pytest

from specivo_speech.media import launcher, runner, sandbox


@pytest.fixture(autouse=True)
def _keep_runner_mode():
    yield
    runner.configure("best_effort")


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
    monkeypatch.setattr(launcher, "apply_landlock", lambda libc, abi, exec_dirs, work_dirs: applied.append(abi))
    config = {"ppid": os.getppid(), "sandbox": mode, "limits": {}, "exec_dirs": [], "work_dirs": []}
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

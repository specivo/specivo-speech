"""Checks of the local profile's data directory (``local.datadir``), without changing it: the
service may be running."""

from __future__ import annotations

from pathlib import Path

from specivo_speech.core import settings_local
from specivo_speech.core.settings import DaemonSettings, HousekeeperSettings, Settings, load_daemon_settings
from specivo_speech.core.settings_base import ConfigurationError
from specivo_speech.doctor import Result, failed, passed, warned
from specivo_speech.local.datadir import DataDir, private_problem
from specivo_speech.media import sandbox


def settings(data: DataDir) -> DaemonSettings:
    """The settings the service on ``data`` runs with."""
    if not data.path.is_dir():
        raise ConfigurationError(f"no data directory at {data.path}: start `specivo-speech local` once, or --data-dir")
    settings_local.apply(data.path, data.secret_key.read_text().strip() if data.secret_key.is_file() else "")
    Settings(), HousekeeperSettings()  # the one process reads all of them: a bad value stops its start
    return load_daemon_settings()


def _private(name: str, path: Path) -> Result:
    if not path.exists():
        return failed(name, "missing: start `specivo-speech local` once")
    problem = private_problem(path)
    return passed(name, "open to its owner only") if problem is None else failed(name, problem)


def _files(data: DataDir) -> Result:
    problems = [problem for path in data.files if (problem := private_problem(path)) is not None]
    if problems:
        return failed("data_files", "; ".join(problems))
    return passed("data_files", "open to their owner only")


def sandbox_off() -> Result:
    """On a system without a sandbox the profile runs without one, and says what that means; a
    server's check fails there."""
    return warned("sandbox_mode", sandbox.OFF_WARNING)


def checks(data: DataDir) -> list[Result]:
    return [
        _private("data_dir", data.path),
        _private("api_key_file", data.api_key),
        _private("secret_key_file", data.secret_key),
        _private("database_file", data.database),
        _files(data),
    ]

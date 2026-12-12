"""Where the API spools uploads (``TMPDIR``, ``core.spool``): named once at the start, never
replaced by ``/tmp`` without a word."""

from __future__ import annotations

import errno
import os
import tempfile
from pathlib import Path

import pytest

from specivo_speech.core import spool
from specivo_speech.core.settings import Settings
from specivo_speech.core.settings_base import ConfigurationError


@pytest.fixture(autouse=True)
def own_tempdir(monkeypatch) -> None:
    """``tempfile`` as in a new process, put back afterwards."""
    monkeypatch.setattr(tempfile, "tempdir", None)


def _full(code: int):
    def create(*args, **kwargs):
        raise OSError(code, os.strerror(code))

    return create


def test_uploads_go_to_tmpdir(tmp_path: Path) -> None:
    spool.use_directory(tmp_path)
    assert tempfile.gettempdir() == str(tmp_path)


def test_without_tmpdir_the_systems_directory_stays() -> None:
    spool.use_directory(None)
    assert tempfile.tempdir is None


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT])
def test_a_full_disk_does_not_prevent_the_start(tmp_path: Path, monkeypatch, code: int) -> None:
    """``tempfile`` alone would take the next directory for the life of the process."""
    monkeypatch.setattr(tempfile, "TemporaryFile", _full(code))
    spool.use_directory(tmp_path)
    assert tempfile.gettempdir() == str(tmp_path)


@pytest.mark.parametrize("code", [errno.EACCES, errno.EROFS])
def test_a_directory_that_is_not_writable_is_refused(tmp_path: Path, monkeypatch, code: int) -> None:
    monkeypatch.setattr(tempfile, "TemporaryFile", _full(code))
    with pytest.raises(ConfigurationError, match="TMPDIR is not writable"):
        spool.use_directory(tmp_path)
    assert tempfile.tempdir is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
def test_a_read_only_directory_is_refused(tmp_path: Path) -> None:
    tmp_path.chmod(0o500)
    with pytest.raises(ConfigurationError, match="TMPDIR is not writable"):
        spool.use_directory(tmp_path)


def test_something_else_than_a_directory_is_refused(tmp_path: Path) -> None:
    (tmp_path / "file").touch()
    for name in ("file", "missing"):
        with pytest.raises(ConfigurationError, match="TMPDIR is not a directory"):
            spool.use_directory(tmp_path / name)


def test_the_setting_is_tmpdir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert Settings().upload_spool_dir == tmp_path
    monkeypatch.setenv("TMPDIR", "")
    assert Settings().upload_spool_dir is None


async def test_the_api_does_not_start_without_its_directory(tmp_path: Path, monkeypatch) -> None:
    from specivo_speech.api import main

    settings = Settings(ENVIRONMENT="development", DATABASE_URL="postgresql://db.example.test/speech")
    settings.upload_spool_dir = tmp_path / "missing"
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    with pytest.raises(ConfigurationError, match="TMPDIR is not a directory"):
        async with main.lifespan(main.app):
            pass

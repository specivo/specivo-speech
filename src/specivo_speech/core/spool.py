"""The directory uploads are spooled to while they arrive (``TMPDIR``).

``tempfile`` looks for its directory once, by writing a file into each candidate, and takes the
next one (``/tmp``) without a word when that fails: a disk that is full at the API's start, or a
volume it may not write to, would send every later upload to the small ``/tmp``. So the API
names the directory itself (``use_directory``) and refuses to start when it is not writable. A
full disk is no reason not to start: the space comes back, and an upload that finds none gets
503 ``busy``.
"""

from __future__ import annotations

import errno
import tempfile
from pathlib import Path

from specivo_speech.core.settings_base import ConfigurationError

NO_ROOM = (errno.ENOSPC, errno.EDQUOT)


def problem(path: Path) -> str | None:
    """Why files cannot be spooled to ``path``, or None. A full disk is no problem."""
    if not path.is_dir():
        return "is not a directory"
    try:
        with tempfile.TemporaryFile(dir=path):
            return None
    except OSError as exc:
        return None if exc.errno in NO_ROOM else f"is not writable ({exc.strerror})"


def use_directory(path: Path | None) -> None:
    """Spool to ``path`` for the life of the process; None (``TMPDIR`` unset): the system's
    temporary directory. ``ConfigurationError`` when ``path`` cannot be used."""
    if path is None:
        return
    if (why := problem(path)) is not None:
        raise ConfigurationError(f"TMPDIR {why}: uploads are spooled there (a directory this user may write to)")
    tempfile.tempdir = str(path.absolute())

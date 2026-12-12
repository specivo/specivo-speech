"""The data directory of the local profile.

    speech.db (and -wal, -shm)   the database
    blobs/  scratch/  models/    stored files, temporary audio, models
    api-key  secret-key          see ``local.credentials``
    lock                         held by the running process

Only its owner may read it (mode 0700): it holds the API key, the recordings and the
transcripts. A directory or a key file that others can read or change stops the start. The lock
(``flock``: the system drops it with the process, however that ends) keeps a second process
off the directory, so the running one knows it is the only writer of the database and the only
worker.
"""

from __future__ import annotations

import fcntl
import os
import stat
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.core import settings_local
from specivo_speech.core.settings_base import ConfigurationError

_OTHERS = stat.S_IRWXG | stat.S_IRWXO


class DataDirError(ConfigurationError):
    """The data directory cannot be used; the message says what to do."""


@dataclass(frozen=True)
class DataDir:
    path: Path  # absolute, links resolved

    @property
    def database(self) -> Path:
        return self.path / settings_local.DATABASE

    @property
    def api_key(self) -> Path:
        return self.path / "api-key"

    @property
    def secret_key(self) -> Path:
        return self.path / "secret-key"

    @classmethod
    def at(cls, path: Path | None) -> DataDir:
        """``path`` as given on the command line (None: the default), not checked."""
        return cls((path or settings_local.default_data_dir()).expanduser().resolve())

    def create(self) -> None:
        """The directory and those in it, made when missing. One that holds no data yet (for
        example only models: ``models install`` made it) is closed to others first."""
        try:
            self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not (self.database.exists() or self.api_key.exists()) and self.path.stat().st_uid == os.getuid():
                self.path.chmod(0o700)
            require_private(self.path)
            for name in (settings_local.BLOBS, settings_local.SCRATCH, settings_local.MODELS):
                (self.path / name).mkdir(mode=0o700, exist_ok=True)
        except OSError as exc:
            raise DataDirError(f"cannot use the data directory {self.path}: {exc.strerror}") from None

    @contextmanager
    def locked(self) -> Generator[None]:
        """Hold the directory for this process alone; ``DataDirError`` when another has it."""
        fd = os.open(self.path / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise DataDirError(
                    f"another `specivo-speech local` uses {self.path}: stop it first, or give this one a "
                    "directory of its own (--data-dir)"
                ) from None
            yield
        finally:
            os.close(fd)


def private_problem(path: Path) -> str | None:
    """Why ``path`` is not this user's alone, and the fix; None when it is."""
    found = path.lstat()
    if stat.S_ISLNK(found.st_mode):
        return f"{path} is a symbolic link: put the real file or directory there"
    if found.st_uid != os.getuid():
        return f"{path} belongs to another user (uid {found.st_uid}): use one of your own"
    if found.st_mode & _OTHERS:
        mode = "700" if stat.S_ISDIR(found.st_mode) else "600"
        return (
            f"{path} is open to other users (mode {stat.S_IMODE(found.st_mode):04o}): close it with "
            f"`chmod {mode} {path}`"
        )
    return None


def require_private(path: Path) -> None:
    if (problem := private_problem(path)) is not None:
        raise DataDirError(problem)

"""Blobs in a local directory: the single-host profiles (one machine, a shared volume).

A key is a relative path under the root. Writes go to a temporary file in
``<root>/.tmp/`` (same file system, so the final ``os.replace`` is atomic) and are
renamed into place; a reader never sees a partial blob. ``.tmp`` cannot collide with a
key (a key segment never starts with "."), and the listing of ``t/`` never sees it.
Deleting a blob also removes the directories it leaves empty (``files/<id>/``, ...).
Each write is flushed to disk (file and directory) before ``put`` returns.

Blob files are created with mode 0600 (``tempfile.mkstemp``): every process that shares
the directory (the API and the daemons) must run as the same user. The images use uid
10005 for all processes.

This module is the only code of the service that touches blob files on disk.
"""

from __future__ import annotations

import os
import stat
import tempfile
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from specivo_speech.blob import keys
from specivo_speech.blob.base import CHUNK, BlobInfo, BlobNotFound, BlobStore, Metered, StoredBlob

_TMP = ".tmp"
# A concurrent delete may remove the target's directory between mkdir and rename.
_RENAME_TRIES = 3


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _info(key: str, st: os.stat_result) -> BlobInfo:
    return BlobInfo(key=key, size=st.st_size, modified=datetime.fromtimestamp(st.st_mtime, UTC))


class LocalBlobStore(BlobStore):
    kind = "local"

    def __init__(self, root: str | Path, scratch_dir: Path | None = None) -> None:
        super().__init__(scratch_dir)
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        target = (self.root / key).resolve()
        # A symbolic link inside the root must not lead out of it.
        if not target.is_relative_to(self.root) or target == self.root:
            raise keys.InvalidKey("blob key leaves the store's directory")
        return target

    # -- write -----------------------------------------------------------------

    def _put(self, key: str, source: Metered) -> StoredBlob:
        target = self._path(key)
        tmp_dir = self.root / _TMP
        tmp_dir.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=tmp_dir, prefix="put-", suffix=".part")
        partial = Path(name)
        try:
            with os.fdopen(fd, "wb") as out:
                while chunk := source.read(CHUNK):
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            self._rename(partial, target)
        except BaseException:
            partial.unlink(missing_ok=True)
            raise
        return source.stored()

    def _rename(self, partial: Path, target: Path) -> None:
        for attempt in range(_RENAME_TRIES):
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(partial, target)
                _fsync_dir(target.parent)  # the rename itself survives a power loss
                return
            except FileNotFoundError:
                if attempt == _RENAME_TRIES - 1 or not partial.exists():
                    raise

    # -- read ------------------------------------------------------------------

    def _open(self, key: str) -> BinaryIO:
        try:
            return self._path(key).open("rb")
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as exc:
            raise BlobNotFound(key) from exc

    def _stat(self, key: str) -> BlobInfo | None:
        try:
            st = self._path(key).stat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        return _info(key, st) if stat.S_ISREG(st.st_mode) else None

    @contextmanager
    def materialise(self, key: str, check: Callable[[], object] | None = None) -> Generator[Path]:
        """The blob's own file: no copy is needed on a local disk."""
        keys.validate(key)
        path = self._path(key)
        if not path.is_file():
            raise BlobNotFound(key)
        yield path

    # -- delete ----------------------------------------------------------------

    def _delete(self, key: str) -> None:
        path = self._path(key)
        try:
            path.unlink()
        except (FileNotFoundError, NotADirectoryError):
            return
        self._prune(path.parent)

    def _prune(self, directory: Path) -> None:
        """Remove the directories a delete left empty, up to (not including) the root."""
        while directory != self.root and directory.is_relative_to(self.root):
            try:
                directory.rmdir()
            except OSError:
                return  # not empty, or gone already
            directory = directory.parent

    # -- list ------------------------------------------------------------------

    def _list(self, prefix: str, start_after: str | None) -> Iterator[BlobInfo]:
        # Walk from the deepest directory the prefix names in full.
        base = prefix.rpartition("/")[0]
        start = self.root / base if base else self.root
        for key, entry in self._walk(start, f"{base}/" if base else "", start_after or ""):
            if not key.startswith(prefix):
                continue
            try:
                yield _info(key, entry.stat(follow_symlinks=False))
            except FileNotFoundError:
                continue  # deleted meanwhile

    def _walk(self, directory: Path, key_prefix: str, after: str) -> Iterator[tuple[str, os.DirEntry[str]]]:
        """Keys under ``directory`` in byte order: a directory sorts as its name plus "/",
        exactly where its keys sort in a flat listing. Subtrees wholly at or before
        ``after`` are skipped without being read."""
        try:
            entries = list(os.scandir(directory))
        except (FileNotFoundError, NotADirectoryError):
            return
        named = sorted(((e.name + "/" if e.is_dir(follow_symlinks=False) else e.name), e) for e in entries)
        for name, entry in named:
            if not key_prefix and name == f"{_TMP}/":
                continue
            key = key_prefix + name
            if name.endswith("/"):
                if key < after and not after.startswith(key):
                    continue
                yield from self._walk(Path(entry.path), key, after)
            elif key > after and entry.is_file(follow_symlinks=False):
                yield key, entry

    # -- incomplete writes ------------------------------------------------------

    def _sweep_incomplete(self, older_than: datetime, limit: int) -> int:
        cutoff = older_than.timestamp()
        removed = 0
        try:
            entries = list(os.scandir(self.root / _TMP))
        except FileNotFoundError:
            return 0
        for entry in entries:
            if removed >= limit:
                break
            try:
                if entry.is_file(follow_symlinks=False) and entry.stat().st_mtime < cutoff:
                    os.unlink(entry.path)
                    removed += 1
            except FileNotFoundError:
                continue
        return removed

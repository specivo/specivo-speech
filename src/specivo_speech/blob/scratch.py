"""Scratch directories of the daemons: ``<SCRATCH_DIR>/<worker id>/``.

``BlobStore.materialise`` copies a blob there when a tool needs a local path (S3), and
removes the copy on every way out of its block. A daemon killed during a copy (out of
memory, a lost host) leaves its copy behind, so each daemon works in a directory of its
own, and a starting daemon removes the directories of the others that no longer run
(``remove_stale``): workers that stopped, that the ``workers`` table does not know, or
that were not seen for a while. Several daemons sharing one ``SCRATCH_DIR`` (one host,
a shared volume) never remove each other's live directories, nor a directory changed
within the last ``min_age_secs`` (a worker that registered a moment ago); two daemons
removing the same stale directory at once do not trip over each other. Entries that
are not a worker id are left alone.
"""

from __future__ import annotations

import logging
import os
import shutil
import time
import uuid
from collections.abc import Collection
from pathlib import Path

from specivo_speech.core.error_text import safe_error

log = logging.getLogger("daemon.scratch")


def worker_dir(base: str | Path, worker_id: uuid.UUID) -> Path:
    """The worker's scratch directory, created (mode 0700) when missing."""
    directory = Path(base) / str(worker_id)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def touch(directory: str | Path) -> None:
    """Mark a live worker's directory as changed now (every heartbeat): a long job that
    writes nothing new there is never taken for a stale directory by another daemon.
    A directory removed meanwhile is created again (mode 0700)."""
    path = Path(directory)
    try:
        os.utime(path)
    except FileNotFoundError:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)


def remove_stale(base: str | Path, live: Collection[uuid.UUID], min_age_secs: float = 0) -> int:
    """Remove the scratch directories under ``base`` whose worker is not in ``live`` and
    that did not change for ``min_age_secs``; returns how many. Errors are logged,
    never raised."""
    try:
        entries = list(os.scandir(base))
    except FileNotFoundError:
        return 0
    except OSError as exc:
        log.warning("Could not list the scratch directory %s: %s", base, safe_error(exc))
        return 0
    removed = 0
    oldest = time.time() - min_age_secs
    for entry in entries:
        owner = _worker_id(entry.name)
        if owner is None or owner in live or not _old_directory(entry, oldest):
            continue
        try:
            shutil.rmtree(entry.path, onexc=_ignore_missing)
        except FileNotFoundError:
            continue  # another daemon removed it first
        except OSError as exc:
            log.warning("Could not remove the scratch directory %s: %s", entry.path, safe_error(exc))
            continue
        removed += 1
    if removed:
        log.info("Removed %d scratch directories of workers that no longer run", removed)
    return removed


def _old_directory(entry: os.DirEntry[str], oldest: float) -> bool:
    try:
        return entry.is_dir(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime <= oldest
    except FileNotFoundError:
        return False


def _ignore_missing(function: object, path: str, exc: BaseException) -> None:
    if not isinstance(exc, FileNotFoundError):
        raise exc


def _worker_id(name: str) -> uuid.UUID | None:
    try:
        parsed = uuid.UUID(name)
    except ValueError:
        return None
    return parsed if str(parsed) == name else None

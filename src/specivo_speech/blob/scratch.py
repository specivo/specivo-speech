"""Scratch directories of the daemons: ``<SCRATCH_DIR>/<worker id>/``.

``BlobStore.materialise`` copies a blob there when a tool needs a local path (S3), and
removes the copy on every way out of its block. A daemon killed during a copy (out of
memory, a lost host) leaves its copy behind, so each daemon works in a directory of its
own, and a starting daemon removes the directories of the others that no longer run
(``remove_stale``): workers that stopped, that the ``workers`` table does not know, or
that were not seen for a while. Several daemons sharing one ``SCRATCH_DIR`` (one host,
a shared volume) never remove each other's live directories. Entries that are not a
worker id are left alone.
"""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from collections.abc import Collection
from pathlib import Path

log = logging.getLogger("daemon.scratch")


def worker_dir(base: str | Path, worker_id: uuid.UUID) -> Path:
    """The worker's scratch directory, created (mode 0700) when missing."""
    directory = Path(base) / str(worker_id)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def remove_stale(base: str | Path, live: Collection[uuid.UUID]) -> int:
    """Remove the scratch directories under ``base`` whose worker is not in ``live``;
    returns how many. Errors are logged, never raised."""
    try:
        entries = list(os.scandir(base))
    except FileNotFoundError:
        return 0
    except OSError as exc:
        log.warning("Could not list the scratch directory: %s", exc)
        return 0
    removed = 0
    for entry in entries:
        owner = _worker_id(entry.name)
        if owner is None or owner in live or not entry.is_dir(follow_symlinks=False):
            continue
        try:
            shutil.rmtree(entry.path)
        except OSError as exc:
            log.warning("Could not remove the scratch directory of worker %s: %s", owner, exc)
            continue
        removed += 1
    if removed:
        log.info("Removed %d scratch directories of workers that no longer run", removed)
    return removed


def _worker_id(name: str) -> uuid.UUID | None:
    try:
        parsed = uuid.UUID(name)
    except ValueError:
        return None
    return parsed if str(parsed) == name else None

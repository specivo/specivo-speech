"""Local blob files of the API: write an upload, remove blobs once their rows are gone.

The keys come from ``store.blob_keys``; until the blob store exists they are paths under
``UPLOADS_DIR`` (file content) and ``TRANSCRIPTS_DIR`` (transcripts).
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

import aiofiles
from fastapi import UploadFile

_CHUNK = 1024 * 1024


class TooLarge(Exception):
    pass


@dataclass(frozen=True)
class StoredBlob:
    size: int
    sha256: str


async def write_upload(upload: UploadFile, target: Path, max_bytes: int) -> StoredBlob:
    """Stream ``upload`` to ``target`` (via a temporary name), with its size and checksum.

    Raises ``TooLarge`` past ``max_bytes``; nothing is left behind on any error.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    size = 0
    try:
        async with aiofiles.open(partial, "wb") as out:
            while chunk := await upload.read(_CHUNK):
                size += len(chunk)
                if size > max_bytes:
                    raise TooLarge
                digest.update(chunk)
                await out.write(chunk)
        os.replace(partial, target)
    except BaseException:
        remove_quietly(partial)
        raise
    return StoredBlob(size=size, sha256=digest.hexdigest())


def remove_quietly(*paths: Path | None) -> None:
    """Delete files (best effort: a missing file is fine)."""
    for path in paths:
        if path is None:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

"""Removing a file's artifacts from disk once its database rows are gone."""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def remove_file_artifacts(file_id, stored_path: str | None, transcript_path: str | None, samples_dir: str) -> None:
    """Delete the upload, the transcript and the speaker-sample directory (best effort)."""
    for path in filter(None, [stored_path, transcript_path]):
        try:
            if os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass
    samples_file_dir = Path(samples_dir) / str(file_id)
    try:
        if samples_file_dir.is_dir():
            shutil.rmtree(samples_file_dir)
    except OSError:
        pass

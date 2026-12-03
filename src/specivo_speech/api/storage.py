"""Removing a file's artifacts from disk once its database rows are gone."""

from __future__ import annotations

import os


def remove_file_artifacts(stored_path: str | None, transcript_path: str | None) -> None:
    """Delete the upload and the transcript (best effort)."""
    for path in filter(None, [stored_path, transcript_path]):
        try:
            if os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass

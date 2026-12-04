"""Storage keys of blobs: only ids, everything of one tenant under ``t/<tenant_id>/``.

Until the blob store exists, the keys are paths relative to ``UPLOADS_DIR`` (file
content) and ``TRANSCRIPTS_DIR`` (transcripts). A key is built from the tenant context
and ids made by the service, never from client input.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from specivo_speech.core.tenant import TenantContext

_CONTENT = "content"


def file_content(tenant: TenantContext, file_id: uuid.UUID) -> str:
    """A file's content, alone in a directory of its own (``files/<id>/``)."""
    return f"t/{tenant.tenant_id}/files/{file_id}/{_CONTENT}"


def transcript(tenant: TenantContext, transcript_id: uuid.UUID) -> str:
    return f"t/{tenant.tenant_id}/transcripts/{transcript_id}.json"


def local_path(root: str | Path, key: str) -> Path:
    """The file of ``key`` under a local directory; refuses keys that leave it."""
    base = Path(root).resolve()
    target = (base / key).resolve()
    if not target.is_relative_to(base):
        raise ValueError("blob key leaves its directory")
    return target


def remove_local(root: str | Path, key: str) -> None:
    """Delete the blob of ``key`` under ``root``, and the file's own directory once empty.

    Best effort: a missing blob is fine, an error is raised only for the blob itself.
    Shared directories (``t/<tenant>/transcripts``) are left alone.
    """
    path = local_path(root, key)
    path.unlink(missing_ok=True)
    if path.name == _CONTENT:
        try:
            path.parent.rmdir()
        except OSError:
            pass  # not empty (a partial upload), or gone already

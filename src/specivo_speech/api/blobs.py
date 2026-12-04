"""The blob store as a FastAPI dependency.

The store's interface is synchronous (``blob.base``). Routes call it only through
``asyncio.to_thread``, so file and network I/O never block the event loop.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from specivo_speech.blob.base import BlobStore
from specivo_speech.blob.factory import open_store
from specivo_speech.core.settings import Settings, get_settings


def get_blob_store(settings: Annotated[Settings, Depends(get_settings)]) -> BlobStore:
    return open_store(settings)


Blobs = Annotated[BlobStore, Depends(get_blob_store)]

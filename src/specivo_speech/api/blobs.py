"""The blob store as a FastAPI dependency, and the threads that call it.

The store's interface is synchronous (``blob.base``). Routes call it only through
``blob_io(...)``: a thread pool of its own (``BLOB_IO_THREADS``), so a slow store (a
large upload, a stalled S3 endpoint) never takes the default pool's threads that
short calls (database ``run_sync`` helpers, status probes) need, and file and network
I/O never block the event loop. The pool is made on first use and shut down with the
app (``close_blob_io``).
"""

from __future__ import annotations

import asyncio
import functools
import threading
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, BinaryIO

from fastapi import Depends

from specivo_speech.blob.base import BlobStore
from specivo_speech.blob.factory import open_store
from specivo_speech.core.settings import Settings, get_settings


def get_blob_store(settings: Annotated[Settings, Depends(get_settings)]) -> BlobStore:
    return open_store(settings)


Blobs = Annotated[BlobStore, Depends(get_blob_store)]

_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None


def _pool() -> ThreadPoolExecutor:
    global _executor
    with _lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(get_settings().blob_io_threads, thread_name_prefix="blob-io")
        return _executor


async def blob_io[T](fn: Callable[..., T], *args: object, **kwargs: object) -> T:
    """Run a blob store call (or work on a stored blob) in the blob I/O threads."""
    return await asyncio.get_running_loop().run_in_executor(_pool(), functools.partial(fn, *args, **kwargs))


def close_blob_io() -> None:
    """Shut the pool down (app shutdown); the next call makes a new one."""
    global _executor
    with _lock:
        executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


async def chunks(stream: BinaryIO, size: int = 1024 * 1024) -> AsyncIterator[bytes]:
    """A stored blob's bytes for a streaming response, read in the blob I/O threads;
    closes the stream at the end (also when the client goes away)."""
    try:
        while chunk := await blob_io(stream.read, size):
            yield chunk
    finally:
        await blob_io(stream.close)

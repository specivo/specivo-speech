"""The blob store interface: one set of operations, a local directory or S3 behind it.

A blob is the bytes behind a key of ``blob.keys``. The database row that names a key
is the truth: a blob is stored before its row is committed, and a blob without a row
is an orphan that the sweep (``blob.sweep``) removes after a grace period.

The interface is synchronous. Workers call it directly; the API runs each call in its
blob I/O threads (``api.blobs.blob_io``), so no file or network I/O happens on the
event loop. One implementation serves both, and boto3, the S3 client, is synchronous anyway.

Every public method checks its key (``keys.validate``) before an implementation sees
it. Implementations provide the ``_``-prefixed methods.

Guarantees, tested against every implementation (``tests/test_blob_contract.py``):

- ``put`` is atomic: until it returns, a reader sees the old blob or none, never a
  partial one. On any error (``TooLarge`` included) nothing new is visible, and the
  store removes what it wrote (a crash may leave an incomplete upload, which
  ``sweep_incomplete`` removes).
- ``put`` enforces ``max_bytes`` while it reads, so an oversized source is never read
  to its end.
- ``delete`` is idempotent: a missing blob is fine.
- ``list`` yields keys in ascending order (byte order), starting after ``start_after``.
"""

from __future__ import annotations

import hashlib
import io
import logging
import sys
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from specivo_speech.blob import keys
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.tenant import TenantContext

_log = logging.getLogger("blob")

CHUNK = 1024 * 1024
# The longest a presigned URL is valid; longer requests are cut to it.
MAX_PRESIGN_SECS = 900


class BlobError(Exception):
    """A blob store operation failed."""


class BlobNotFound(BlobError, LookupError):
    """No blob under the key."""


class TooLarge(BlobError):
    """The source is longer than ``max_bytes``."""

    def __init__(self, max_bytes: int) -> None:
        super().__init__(f"blob exceeds {max_bytes} bytes")
        self.max_bytes = max_bytes


@dataclass(frozen=True, slots=True)
class StoredBlob:
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class BlobInfo:
    key: str
    size: int
    # When the blob was last written (UTC).
    modified: datetime


class Metered(io.RawIOBase):
    """A readable wrapper that counts and hashes what passes through it, and raises
    ``TooLarge`` as soon as more than ``max_bytes`` were read."""

    def __init__(self, source: BinaryIO, max_bytes: int | None) -> None:
        self._source = source
        self._max = max_bytes
        self.size = 0
        self._digest = hashlib.sha256()

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self.read_full(sys.maxsize)  # to the end, chunk by chunk
        data = self._source.read(size)
        if not data:
            return b""
        self.size += len(data)
        if self._max is not None and self.size > self._max:
            raise TooLarge(self._max)
        self._digest.update(data)
        return data

    def read_full(self, size: int) -> bytes:
        """Up to ``size`` bytes; fewer only at the end of the source."""
        parts: list[bytes] = []
        missing = size
        while missing > 0 and (data := self.read(min(missing, CHUNK))):
            parts.append(data)
            missing -= len(data)
        return b"".join(parts)

    def stored(self) -> StoredBlob:
        return StoredBlob(size=self.size, sha256=self._digest.hexdigest())


class BlobStore(ABC):
    """See the module docstring. ``scratch_dir`` is where ``materialise`` puts copies
    (None: the system's temporary directory)."""

    kind: str = ""

    def __init__(self, scratch_dir: Path | None = None) -> None:
        self.scratch_dir = scratch_dir

    # -- the operations ------------------------------------------------------

    def put(self, key: str, source: BinaryIO, *, max_bytes: int | None = None) -> StoredBlob:
        """Store everything ``source`` yields under ``key`` (replacing a blob there),
        atomically. Returns the size and sha256 of what was stored."""
        return self._put(keys.validate(key), Metered(source, max_bytes))

    def put_bytes(self, key: str, data: bytes) -> StoredBlob:
        return self.put(key, io.BytesIO(data))

    def open(self, key: str) -> BinaryIO:
        """A stream of the blob's bytes; close it (``with store.open(key) as f``).
        ``BlobNotFound`` when there is none."""
        return self._open(keys.validate(key))

    def read_bytes(self, key: str) -> bytes:
        with self.open(key) as stream:
            return stream.read()

    def read_head(self, key: str, size: int) -> bytes:
        """The first ``size`` bytes of the blob (fewer when it is shorter), without reading or
        fetching the rest."""
        return self._read_head(keys.validate(key), size)

    def stat(self, key: str) -> BlobInfo | None:
        return self._stat(keys.validate(key))

    def exists(self, key: str) -> bool:
        return self.stat(key) is not None

    def delete(self, key: str) -> None:
        """Remove the blob; nothing happens when there is none."""
        self._delete(keys.validate(key))

    def list(self, prefix: str, *, start_after: str | None = None) -> Iterator[BlobInfo]:
        """Blobs whose key starts with ``prefix``, in ascending key order, after
        ``start_after`` when given. Lazy: a caller that stops early reads no more."""
        keys.validate_prefix(prefix)
        if start_after is not None:
            keys.validate(start_after)
        return self._list(prefix, start_after)

    def delete_prefix(self, prefix: str) -> int:
        """Delete every blob under ``prefix`` (a tenant purge); returns how many."""
        if not prefix.endswith("/"):
            raise keys.InvalidKey("a prefix to delete must end with '/'")
        count = 0
        for info in self.list(prefix):
            self.delete(info.key)
            count += 1
        return count

    def sweep_incomplete(self, older_than: datetime, limit: int) -> int:
        """Remove at most ``limit`` writes that never completed (a crash during ``put``)
        and started before ``older_than``; returns how many."""
        return self._sweep_incomplete(older_than, limit)

    def presign_get(self, key: str, ttl_secs: int, download_name: str = "download") -> str | None:
        """A URL that reads the blob without credentials for ``ttl_secs`` (at most
        ``MAX_PRESIGN_SECS``), or None when the store cannot make one (local). The URL's
        response is an attachment named ``download_name`` (plain ASCII, made by the
        caller, never a client's file name), typed ``application/octet-stream``."""
        keys.validate(key)
        return None

    @contextmanager
    def materialise(self, key: str, check: Callable[[], object] | None = None) -> Generator[Path]:
        """The blob as a local file for tools that need a path (ffmpeg, the engines),
        for the duration of the ``with`` block. A copy in ``scratch_dir`` is removed on
        every way out of the block. ``check`` runs between chunks of the copy and may
        raise to stop it (a shutdown, a lost lease). Do not write to the file."""
        keys.validate(key)
        handle = tempfile.NamedTemporaryFile(dir=self.scratch_dir, prefix="blob-", suffix=".tmp", delete=False)
        copy = Path(handle.name)
        try:
            with handle, self.open(key) as source:
                while chunk := source.read(CHUNK):
                    handle.write(chunk)
                    if check is not None:
                        check()
            yield copy
        finally:
            copy.unlink(missing_ok=True)

    def for_tenant(self, tenant: TenantContext) -> TenantBlobs:
        """The store as one tenant may use it: keys outside its prefix are refused."""
        return TenantBlobs(self, tenant)

    # -- what an implementation provides ---------------------------------------

    @abstractmethod
    def _put(self, key: str, source: Metered) -> StoredBlob: ...

    @abstractmethod
    def _open(self, key: str) -> BinaryIO: ...

    def _read_head(self, key: str, size: int) -> bytes:
        head = b""
        with self._open(key) as stream:
            while len(head) < size and (data := stream.read(size - len(head))):
                head += data
        return head

    @abstractmethod
    def _stat(self, key: str) -> BlobInfo | None: ...

    @abstractmethod
    def _delete(self, key: str) -> None: ...

    @abstractmethod
    def _list(self, prefix: str, start_after: str | None) -> Iterator[BlobInfo]: ...

    @abstractmethod
    def _sweep_incomplete(self, older_than: datetime, limit: int) -> int: ...


class TenantBlobs:
    """A blob store bound to one tenant: every key must start with ``t/<tenant_id>/``
    (``keys.KeyOutsideTenant`` otherwise). The API and the workers use the store only
    through this view; only the cross-tenant sweep uses the store itself."""

    def __init__(self, store: BlobStore, tenant: TenantContext) -> None:
        self.store = store
        self.tenant = tenant

    def _own(self, key: str) -> str:
        return keys.check_tenant(self.tenant, key)

    def put(self, key: str, source: BinaryIO, *, max_bytes: int | None = None) -> StoredBlob:
        return self.store.put(self._own(key), source, max_bytes=max_bytes)

    def put_bytes(self, key: str, data: bytes) -> StoredBlob:
        return self.store.put_bytes(self._own(key), data)

    def open(self, key: str) -> BinaryIO:
        return self.store.open(self._own(key))

    def read_bytes(self, key: str) -> bytes:
        return self.store.read_bytes(self._own(key))

    def read_head(self, key: str, size: int) -> bytes:
        return self.store.read_head(self._own(key), size)

    def stat(self, key: str) -> BlobInfo | None:
        return self.store.stat(self._own(key))

    def exists(self, key: str) -> bool:
        return self.store.exists(self._own(key))

    def delete(self, key: str) -> None:
        self.store.delete(self._own(key))

    def remove(self, keys: Iterable[str]) -> int:
        """Delete these blobs, best effort; how many went. One that cannot be deleted is
        logged and left: it belongs to no live row once its deletion is committed, so the
        blob sweep removes it later. The one removal of a deletion's blobs, for the API
        (through its blob thread pool), the workers and the housekeeper."""
        removed = 0
        for key in keys:
            try:
                self.delete(key)
                removed += 1
            except Exception as exc:
                _log.warning("Could not remove a blob of tenant %s: %s", self.tenant.tenant_id, safe_error(exc))
        return removed

    def presign_get(self, key: str, ttl_secs: int, download_name: str = "download") -> str | None:
        return self.store.presign_get(self._own(key), ttl_secs, download_name)

    def materialise(self, key: str, check: Callable[[], object] | None = None) -> AbstractContextManager[Path]:
        return self.store.materialise(self._own(key), check)

    def delete_prefix(self, prefix: str) -> int:
        """Every blob of the tenant under ``prefix`` (ending in "/"); returns how many."""
        return self.store.delete_prefix(self._own(prefix.removesuffix("/")) + "/")

    def delete_all(self) -> int:
        """Every blob of the tenant (a tenant purge)."""
        return self.store.delete_prefix(keys.tenant_prefix(self.tenant))

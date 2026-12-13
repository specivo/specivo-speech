"""The blob store contract: the same tests against the local directory and S3.

``blob_store`` (tests/conftest.py) is each implementation in turn; the S3 one runs
against the S3-compatible test server (marked ``s3``) under a key prefix of its own,
with the smallest part size S3 allows, so multipart uploads are exercised.
"""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from specivo_speech.blob import keys
from specivo_speech.blob.base import CHUNK, BlobNotFound, BlobStore, TooLarge
from specivo_speech.blob.local import LocalBlobStore
from specivo_speech.blob.s3 import S3BlobStore
from specivo_speech.core.tenant import TenantContext
from tests.conftest import TEST_S3_PART_SIZE, make_s3_store

NORTH = TenantContext(uuid.UUID("01900000-0000-7000-8000-00000000000a"))
SOUTH = TenantContext(uuid.UUID("01900000-0000-7000-8000-00000000000b"))
# More than two parts at the S3 test part size: three parts, the last one short.
LARGE = TEST_S3_PART_SIZE * 2 + 12345


def _key(name: str = "content", tenant: TenantContext = NORTH) -> str:
    return f"{keys.tenant_prefix(tenant)}files/{uuid.uuid4()}/{name}"


class CountingSource(io.RawIOBase):
    """A source of ``size`` bytes that counts how much was read, and can fail midway."""

    def __init__(self, size: int, fail_after: int | None = None) -> None:
        self.size, self.fail_after, self.read_bytes = size, fail_after, 0

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:
        if self.fail_after is not None and self.read_bytes >= self.fail_after:
            raise OSError("client went away")
        n = self.size - self.read_bytes if n is None or n < 0 else min(n, self.size - self.read_bytes)
        self.read_bytes += n
        return b"a" * n


def _incomplete(store: BlobStore) -> int:
    """Writes left unfinished: .tmp files (local), open multipart uploads (S3)."""
    return store.sweep_incomplete(datetime.now(UTC) + timedelta(days=1), 1000)


# --- put and read ---------------------------------------------------------------------------


def test_put_then_read(blob_store: BlobStore) -> None:
    key = _key()
    stored = blob_store.put(key, io.BytesIO(b"spoken words"))
    assert (stored.size, stored.sha256) == (12, hashlib.sha256(b"spoken words").hexdigest())
    assert blob_store.read_bytes(key) == b"spoken words"
    info = blob_store.stat(key)
    assert info is not None and (info.key, info.size) == (key, 12)
    assert info.modified.tzinfo is not None
    assert abs(info.modified - datetime.now(UTC)) < timedelta(minutes=5)
    assert blob_store.exists(key)


def test_put_replaces_a_blob(blob_store: BlobStore) -> None:
    key = _key()
    blob_store.put_bytes(key, b"first")
    blob_store.put_bytes(key, b"second version")
    assert blob_store.read_bytes(key) == b"second version"


def test_an_empty_blob(blob_store: BlobStore) -> None:
    key = _key()
    assert blob_store.put_bytes(key, b"").size == 0
    assert blob_store.read_bytes(key) == b""


def test_a_large_blob_streams_in_parts(blob_store: BlobStore) -> None:
    key = _key()
    data = bytes(range(256)) * (LARGE // 256) + b"tail"
    stored = blob_store.put(key, io.BytesIO(data))
    assert (stored.size, stored.sha256) == (len(data), hashlib.sha256(data).hexdigest())
    with blob_store.open(key) as stream:
        first = stream.read(1000)
        rest = stream.read()
    assert first + rest == data
    assert _incomplete(blob_store) == 0


def test_open_streams_without_reading_everything(blob_store: BlobStore) -> None:
    key = _key()
    blob_store.put_bytes(key, b"0123456789" * 1000)
    with blob_store.open(key) as stream:
        assert stream.read(5) == b"01234"
        assert stream.read(3) == b"567"


def test_the_head_of_a_blob(blob_store: BlobStore) -> None:
    content = bytes(range(256)) * 1024
    key, empty = _key(), _key()
    blob_store.put_bytes(key, content)
    blob_store.put_bytes(empty, b"")
    assert blob_store.read_head(key, 1000) == content[:1000]
    assert blob_store.read_head(key, 10**9) == content
    assert blob_store.read_head(empty, 1000) == b""
    assert blob_store.for_tenant(NORTH).read_head(key, 5) == content[:5]
    with pytest.raises(BlobNotFound):
        blob_store.read_head(_key(), 10)


@pytest.mark.s3
def test_s3_sends_no_more_than_the_head(s3_client, tmp_path: Path) -> None:
    store = make_s3_store(s3_client)
    key = _key()
    store.put_bytes(key, bytes(1_000_000))
    sent: list[int] = []

    def seen(http_response, parsed, model, **_kwargs) -> None:
        sent.append(parsed["ContentLength"])

    s3_client.meta.events.register("after-call.s3.GetObject", seen)
    try:
        assert len(store.read_head(key, 65_536)) == 65_536
    finally:
        s3_client.meta.events.unregister("after-call.s3.GetObject", seen)
    assert sent == [65_536]


def test_a_missing_blob(blob_store: BlobStore) -> None:
    key = _key()
    assert blob_store.stat(key) is None
    assert not blob_store.exists(key)
    with pytest.raises(BlobNotFound):
        blob_store.open(key)
    with pytest.raises(BlobNotFound):
        blob_store.read_bytes(key)


# --- atomicity and limits ----------------------------------------------------------------


@pytest.mark.parametrize("size", [100, LARGE])
def test_too_large_stops_reading_and_leaves_nothing(blob_store: BlobStore, size: int) -> None:
    key = _key()
    limit = size - 1
    source = CountingSource(size + TEST_S3_PART_SIZE * 3)
    with pytest.raises(TooLarge):
        blob_store.put(key, source, max_bytes=limit)  # ty: ignore[invalid-argument-type]
    assert source.read_bytes <= limit + 1024 * 1024  # stopped within a chunk of the limit
    assert blob_store.stat(key) is None
    assert _incomplete(blob_store) == 0


def test_exactly_the_limit_is_accepted(blob_store: BlobStore) -> None:
    key = _key()
    assert blob_store.put(key, io.BytesIO(b"12345"), max_bytes=5).size == 5


@pytest.mark.parametrize("fail_after", [10, TEST_S3_PART_SIZE + 10])
def test_a_failing_source_leaves_the_old_blob(blob_store: BlobStore, fail_after: int) -> None:
    key = _key()
    blob_store.put_bytes(key, b"the old one")
    with pytest.raises(OSError, match="client went away"):
        blob_store.put(key, CountingSource(LARGE, fail_after=fail_after))  # ty: ignore[invalid-argument-type]
    assert blob_store.read_bytes(key) == b"the old one"
    assert _incomplete(blob_store) == 0


# --- delete ---------------------------------------------------------------------------------


def test_delete_is_idempotent(blob_store: BlobStore) -> None:
    key = _key()
    blob_store.put_bytes(key, b"x")
    blob_store.delete(key)
    blob_store.delete(key)
    assert blob_store.stat(key) is None
    assert list(blob_store.list(keys.tenant_prefix(NORTH))) == []


def test_delete_prefix(blob_store: BlobStore) -> None:
    mine = [_key() for _ in range(3)]
    other = _key(tenant=SOUTH)
    for key in [*mine, other]:
        blob_store.put_bytes(key, b"x")
    assert blob_store.for_tenant(NORTH).delete_all() == 3
    assert [info.key for info in blob_store.list("t/")] == [other]
    with pytest.raises(keys.InvalidKey):
        blob_store.delete_prefix("t")


# --- list -----------------------------------------------------------------------------------


def test_list_is_ordered_and_continues_after_a_key(blob_store: BlobStore) -> None:
    stored = sorted([_key(), _key(), _key(tenant=SOUTH), f"{keys.tenant_prefix(NORTH)}transcripts/{uuid.uuid4()}.json"])
    for key in stored:
        blob_store.put_bytes(key, key.encode())
    listed = list(blob_store.list("t/"))
    assert [i.key for i in listed] == stored
    assert [i.size for i in listed] == [len(k) for k in stored]
    assert [i.key for i in blob_store.list("t/", start_after=stored[1])] == stored[2:]
    assert [i.key for i in blob_store.list(keys.tenant_prefix(SOUTH))] == [
        stored_key for stored_key in stored if str(SOUTH.tenant_id) in stored_key
    ]
    # A prefix that ends inside a segment, as S3 treats it.
    partial = stored[0][: len("t/") + 10]
    assert [i.key for i in blob_store.list(partial)] == [k for k in stored if k.startswith(partial)]


def test_list_of_an_empty_store(blob_store: BlobStore) -> None:
    assert list(blob_store.list("t/")) == []
    assert list(blob_store.list("t/", start_after=_key())) == []


def test_list_is_lazy(blob_store: BlobStore) -> None:
    for _ in range(3):
        blob_store.put_bytes(_key(), b"x")
    listing = blob_store.list("t/")
    assert next(listing).size == 1


# --- keys and tenants ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    ["", "/t/a", "t/../a", "t//a", "t/a/", ".tmp/put-1.part", "t/./a", "t/a b", "t/a\nb", "t/é", "x" * 600],
)
def test_malformed_keys_are_refused(blob_store: BlobStore, bad: str) -> None:
    with pytest.raises(keys.InvalidKey):
        blob_store.put_bytes(bad, b"x")
    with pytest.raises(keys.InvalidKey):
        blob_store.stat(bad)
    with pytest.raises(keys.InvalidKey):
        blob_store.delete(bad)


def test_a_tenant_view_refuses_other_tenants_keys(blob_store: BlobStore) -> None:
    south_key = _key(tenant=SOUTH)
    blob_store.put_bytes(south_key, b"south")
    north = blob_store.for_tenant(NORTH)
    for call in (
        lambda: north.read_bytes(south_key),
        lambda: north.delete(south_key),
        lambda: north.put_bytes(south_key, b"x"),
        lambda: north.stat(south_key),
        lambda: north.materialise(south_key).__enter__(),
        lambda: north.presign_get(south_key, 60),
    ):
        with pytest.raises(keys.KeyOutsideTenant):
            call()
    assert blob_store.read_bytes(south_key) == b"south"
    own = _key()
    north.put_bytes(own, b"north")
    assert north.read_bytes(own) == b"north" and north.exists(own)


# --- local copies -------------------------------------------------------------------------


def test_materialise_gives_a_readable_file(blob_store: BlobStore) -> None:
    key = _key()
    blob_store.put_bytes(key, b"spoken words")
    with blob_store.materialise(key) as local:
        assert Path(local).read_bytes() == b"spoken words"
    if blob_store.kind != "local":
        assert not Path(local).exists()
    assert blob_store.scratch_dir is not None
    assert list(blob_store.scratch_dir.iterdir()) == []


def test_materialise_cleans_up_on_an_error(blob_store: BlobStore) -> None:
    key = _key()
    blob_store.put_bytes(key, b"spoken words")
    with pytest.raises(RuntimeError), blob_store.materialise(key):
        raise RuntimeError("ffmpeg failed")
    assert blob_store.scratch_dir is not None
    assert list(blob_store.scratch_dir.iterdir()) == []


def test_materialise_of_a_missing_blob(blob_store: BlobStore) -> None:
    with pytest.raises(BlobNotFound), blob_store.materialise(_key()):
        pass
    assert blob_store.scratch_dir is not None
    assert list(blob_store.scratch_dir.iterdir()) == []


# --- incomplete writes and presigned reads --------------------------------------------------


def test_only_old_incomplete_writes_are_removed(blob_store: BlobStore) -> None:
    _start_incomplete_write(blob_store)
    assert blob_store.sweep_incomplete(datetime.now(UTC) - timedelta(hours=1), 10) == 0
    assert blob_store.sweep_incomplete(datetime.now(UTC) + timedelta(hours=1), 10) == 1
    assert blob_store.sweep_incomplete(datetime.now(UTC) + timedelta(hours=1), 10) == 0


def test_incomplete_writes_are_removed_up_to_the_limit(blob_store: BlobStore) -> None:
    for _ in range(3):
        _start_incomplete_write(blob_store)
    later = datetime.now(UTC) + timedelta(hours=1)
    assert [blob_store.sweep_incomplete(later, 2) for _ in range(3)] == [2, 1, 0]


@pytest.mark.s3
def test_s3_incomplete_uploads_outside_the_layout_are_left_alone(s3_client, tmp_path: Path) -> None:
    from tests.conftest import make_s3_store

    store = make_s3_store(s3_client, tmp_path)
    other = s3_client.create_multipart_upload(Bucket=store.bucket, Key=f"{store.prefix}backup/archive.tar")
    try:
        assert store.sweep_incomplete(datetime.now(UTC) + timedelta(hours=1), 10) == 0
    finally:
        s3_client.abort_multipart_upload(Bucket=store.bucket, Key=other["Key"], UploadId=other["UploadId"])


def _start_incomplete_write(store: BlobStore) -> None:
    """What a crash in the middle of ``put`` leaves behind."""
    if isinstance(store, LocalBlobStore):
        tmp = store.root / ".tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        handle, _ = tempfile.mkstemp(dir=tmp, prefix="put-crashed-", suffix=".part")
        os.write(handle, b"half")
        os.close(handle)
    else:
        assert isinstance(store, S3BlobStore)
        store.client.create_multipart_upload(Bucket=store.bucket, Key=store.prefix + _key())


def test_presigned_reads(blob_store: BlobStore) -> None:
    key = _key()
    blob_store.put_bytes(key, b"spoken words")
    url = blob_store.presign_get(key, 60)
    if blob_store.kind == "local":
        assert url is None
        return
    assert url is not None
    answer = httpx.get(url)
    assert answer.content == b"spoken words"
    # Always a download: never rendered by a browser that opens the link.
    assert answer.headers["content-type"] == "application/octet-stream"
    assert answer.headers["content-disposition"] == 'attachment; filename="download"'


def test_presigned_reads_last_at_most_15_minutes(blob_store: BlobStore) -> None:
    from urllib.parse import parse_qs, urlparse

    url = blob_store.presign_get(_key(), 86400)
    if blob_store.kind == "local":
        assert url is None
        return
    assert url is not None
    assert parse_qs(urlparse(url).query)["X-Amz-Expires"] == ["900"]


def test_materialise_stops_between_chunks(blob_store: BlobStore) -> None:
    key = _key()
    blob_store.put_bytes(key, b"a" * (3 * CHUNK))
    calls: list[int] = []

    def check() -> None:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("stop requested")

    if blob_store.kind == "local":
        with blob_store.materialise(key, check):
            pass  # the blob's own file: nothing to copy, nothing to stop
        return
    with pytest.raises(RuntimeError), blob_store.materialise(key, check):
        raise AssertionError("the block must not run")
    assert len(calls) == 2
    assert blob_store.scratch_dir is not None
    assert list(blob_store.scratch_dir.iterdir()) == []


def test_metered_read_without_a_size_reads_to_the_end() -> None:
    from specivo_speech.blob.base import Metered

    metered = Metered(io.BytesIO(b"a" * (2 * CHUNK + 5)), max_bytes=None)
    assert len(metered.read()) == 2 * CHUNK + 5
    assert metered.read() == b""
    assert metered.stored().size == 2 * CHUNK + 5


def test_a_tenant_view_deletes_only_its_own_prefix(blob_store: BlobStore) -> None:
    south_key = _key(tenant=SOUTH)
    blob_store.put_bytes(south_key, b"south")
    north = blob_store.for_tenant(NORTH)
    south_prefix = south_key.rsplit("/", 1)[0] + "/"
    with pytest.raises(keys.KeyOutsideTenant):
        north.delete_prefix(south_prefix)
    with pytest.raises(keys.KeyOutsideTenant):
        north.delete_prefix(keys.tenant_prefix(SOUTH))
    assert blob_store.read_bytes(south_key) == b"south"

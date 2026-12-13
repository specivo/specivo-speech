"""What only the local directory store does, the key layout, and the store factory."""

from __future__ import annotations

import io
import os
import uuid
from pathlib import Path

import pytest

from specivo_speech.blob import keys
from specivo_speech.blob.base import BlobNotFound
from specivo_speech.blob.factory import config_from, open_store
from specivo_speech.blob.local import LocalBlobStore
from specivo_speech.core.settings import BlobSettings
from specivo_speech.core.tenant import TenantContext

TENANT = TenantContext(uuid.UUID("01900000-0000-7000-8000-00000000000a"))
FILE_ID = uuid.UUID("01900000-0000-7000-8000-0000000000f1")


@pytest.fixture
def store(tmp_path: Path) -> LocalBlobStore:
    return LocalBlobStore(tmp_path / "blobs")


def test_a_blob_is_a_file_under_its_key(store: LocalBlobStore) -> None:
    key = keys.file_content(TENANT, FILE_ID)
    store.put_bytes(key, b"spoken words")
    assert (store.root / key).read_bytes() == b"spoken words"
    with store.materialise(key) as local:
        assert local == store.root / key  # no copy on a local disk


def test_delete_removes_the_directories_it_empties(store: LocalBlobStore) -> None:
    key = keys.file_content(TENANT, FILE_ID)
    store.put_bytes(key, b"x")
    store.delete(key)
    assert store.root.exists()
    assert list(store.root.rglob("*")) == [store.root / ".tmp"]


def test_shared_directories_stay_while_they_hold_blobs(store: LocalBlobStore) -> None:
    first, second = (keys.transcript(TENANT, uuid.uuid4()) for _ in range(2))
    store.put_bytes(first, b"1")
    store.put_bytes(second, b"2")
    store.delete(first)
    assert store.read_bytes(second) == b"2"


def test_writes_in_progress_are_never_listed(store: LocalBlobStore) -> None:
    (store.root / ".tmp").mkdir(parents=True)
    (store.root / ".tmp" / "put-x.part").write_bytes(b"half")
    assert list(store.list("")) == []


def test_a_symbolic_link_out_of_the_directory_is_refused(store: LocalBlobStore, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "content").write_bytes(b"not a blob")
    link = store.root / "t" / str(TENANT.tenant_id) / "files"
    link.parent.mkdir(parents=True)
    os.symlink(outside, link)
    key = f"t/{TENANT.tenant_id}/files/content"
    with pytest.raises(keys.InvalidKey):
        store.read_bytes(key)
    with pytest.raises(keys.InvalidKey):
        store.put(key, io.BytesIO(b"x"))
    assert (outside / "content").read_bytes() == b"not a blob"


def test_a_directory_is_not_a_blob(store: LocalBlobStore) -> None:
    key = keys.file_content(TENANT, FILE_ID)
    store.put_bytes(key, b"x")
    directory = key.rsplit("/", 1)[0]
    assert store.stat(directory) is None
    with pytest.raises(BlobNotFound):
        store.read_bytes(directory)


def test_a_put_survives_a_concurrent_delete_of_its_directory(
    store: LocalBlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rename retries once the directory a delete pruned is made again."""
    key = keys.file_content(TENANT, FILE_ID)
    real_replace = os.replace
    calls = []

    def replace_after_a_prune(src, dst):
        calls.append(dst)
        if len(calls) == 1:
            Path(dst).parent.rmdir()
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace_after_a_prune)
    store.put_bytes(key, b"x")
    assert store.read_bytes(key) == b"x" and len(calls) == 2


# --- the key layout -------------------------------------------------------------------------


def test_keys_are_built_from_ids_under_the_tenant() -> None:
    tid = TENANT.tenant_id
    assert keys.file_content(TENANT, FILE_ID) == f"t/{tid}/files/{FILE_ID}/content"
    attempt = uuid.uuid4()
    assert keys.file_content(TENANT, FILE_ID, attempt) == f"t/{tid}/files/{FILE_ID}/content-{attempt}"
    assert keys.transcript(TENANT, FILE_ID) == f"t/{tid}/transcripts/{FILE_ID}.json.zst"
    assert keys.check_tenant(TENANT, keys.file_content(TENANT, FILE_ID))


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        (f"t/{TENANT.tenant_id}/files/{FILE_ID}/content", ("file", FILE_ID)),
        (f"t/{TENANT.tenant_id}/transcripts/{FILE_ID}.json.zst", ("transcript", FILE_ID)),
        (f"t/{TENANT.tenant_id}/work/{FILE_ID}/audio.flac", ("work", FILE_ID)),
        (f"t/{TENANT.tenant_id}/files/{FILE_ID}/content-{FILE_ID}", ("file", FILE_ID)),
        (f"t/{TENANT.tenant_id}/files/{FILE_ID}/content-1", None),
        (f"t/{TENANT.tenant_id}/files/{FILE_ID}/other", None),
        (f"t/{TENANT.tenant_id}/files/not-an-id/content", None),
        (f"t/{TENANT.tenant_id}/transcripts/{FILE_ID}.txt", None),
        (f"t/not-a-tenant/files/{FILE_ID}/content", None),
        (f"t/{str(TENANT.tenant_id).upper()}/files/{FILE_ID}/content", None),
        ("x/y/z/w", None),
    ],
)
def test_parse(key: str, expected: tuple[str, uuid.UUID] | None) -> None:
    parsed = keys.parse(key)
    if expected is None:
        assert parsed is None
    else:
        assert parsed is not None and (parsed.kind, parsed.id, parsed.tenant_id) == (*expected, TENANT.tenant_id)


# --- the factory ----------------------------------------------------------------------------


def test_the_factory_makes_one_store_per_configuration(tmp_path: Path) -> None:
    settings = BlobSettings(BLOB_LOCAL_DIR=str(tmp_path / "a"))
    store = open_store(settings)
    assert isinstance(store, LocalBlobStore) and store.root == (tmp_path / "a").resolve()
    assert open_store(BlobSettings(BLOB_LOCAL_DIR=str(tmp_path / "a"))) is store
    assert open_store(BlobSettings(BLOB_LOCAL_DIR=str(tmp_path / "b"))) is not store


def test_the_factory_makes_an_s3_store() -> None:
    from specivo_speech.blob.s3 import S3BlobStore

    settings = BlobSettings(
        BLOB_STORE="s3",
        S3_BUCKET="speech-blobs",
        S3_ENDPOINT_URL="https://s3.example.test",
        S3_ACCESS_KEY_ID="example-key-id",
        S3_SECRET_ACCESS_KEY="example-secret-value",
        S3_KEY_PREFIX="speech/",
        S3_PART_SIZE_MB=8,
    )
    config = config_from(settings)
    assert "example-secret-value" not in repr(config)
    store = open_store(settings)
    assert isinstance(store, S3BlobStore)
    assert (store.bucket, store.prefix, store.config.part_size) == ("speech-blobs", "speech/", 8 * 1024 * 1024)
    assert store.client.meta.endpoint_url == "https://s3.example.test"
    assert store.client.meta.config.s3["addressing_style"] == "path"

"""``/v1/files``: upload, read, list, download, delete."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryFile

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from specivo_speech.api.v1.errors import ApiError
from specivo_speech.core.ids import new_id
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.tables import files, idempotency_keys
from tests import helpers
from tests.conftest import auth_headers, other_headers
from tests.v1 import CONTENT, create_job, error, field_codes, upload

# Also run on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = pytest.mark.both_dialects

MIB = 1024 * 1024


def _blob_files(settings) -> list[Path]:
    """Every file under the local blob store's directory (incomplete writes included)."""
    return [p for p in Path(settings.blob_local_dir).rglob("*") if p.is_file()]


def _rows(table, **where):
    stmt = select(table)
    for name, value in where.items():
        stmt = stmt.where(table.c[name] == value)
    with guard.unguarded(), begin() as conn:
        return [dict(r) for r in conn.execute(stmt).mappings()]


async def _post(client: AsyncClient, content: bytes = CONTENT, **data: str):
    return await client.post(
        "/v1/files", data=data, files={"file": ("t.mp3", content, "audio/mpeg")}, headers=auth_headers()
    )


class TestUpload:
    async def test_stores_the_content_and_answers_201_with_location(self, client: AsyncClient, test_settings) -> None:
        resp = await _post(client, client_ref="lesson-1", metadata=json.dumps({"course": "a1"}))
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert resp.headers["location"] == f"/v1/files/{body['id']}"
        assert (body["status"], body["role"], body["bytes"]) == ("ready", "source", len(CONTENT))
        # the part's own file name is ignored: only the `filename` field is stored
        assert (body["filename"], body["client_ref"], body["metadata"]) == (None, "lesson-1", {"course": "a1"})
        assert body["sha256"] == hashlib.sha256(CONTENT).hexdigest()
        assert body["expires_at"] is not None and body["deleted_at"] is None  # 24 hours after use, by default
        (row,) = _rows(files, id=uuid.UUID(body["id"]))
        assert row["keep_after_use_secs"] == 24 * 3600
        assert row["blob_key"] == f"t/{row['tenant_id']}/files/{row['id']}/content"
        assert helpers.store_of(test_settings).read_bytes(row["blob_key"]) == CONTENT

    async def test_the_filename_part_wins(self, client: AsyncClient) -> None:
        assert (await upload(client, part_name="x.mp3", filename="lesson.mp3"))["filename"] == "lesson.mp3"

    async def test_bad_metadata_names_the_form_field(self, client: AsyncClient, test_settings) -> None:
        resp = await _post(client, metadata="{not json")
        assert field_codes(resp) == [("form", "metadata", "invalid_json")]
        assert _rows(files) == [] and _blob_files(test_settings) == []

    async def test_an_unknown_form_field_is_refused(self, client: AsyncClient) -> None:
        resp = await _post(client, language="en")
        assert field_codes(resp) == [("form", "language", "unknown_field")]

    async def test_without_the_file_part(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/v1/files", data={"client_ref": "x"}, files={"other": ("a", b"b")}, headers=auth_headers()
        )
        assert ("form", "file", "missing") in field_codes(resp)

    async def test_plain_text_is_unsupported_media(self, client: AsyncClient) -> None:
        resp = await client.post("/v1/files", content=b"x", headers={**auth_headers(), "Content-Type": "text/plain"})
        assert error(resp, 415)["code"] == "unsupported_media_type"

    async def test_too_large_leaves_nothing_behind(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "max_upload_bytes", 4)
        resp = await _post(client, b"too long")
        assert error(resp, 413)["code"] == "too_large"
        assert _rows(files) == [] and _blob_files(test_settings) == []

    async def test_a_full_blob_store_is_503_busy(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        from specivo_speech.blob.local import LocalBlobStore

        def no_room(*args, **kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(LocalBlobStore, "_put", no_room)
        resp = await _post(client)
        assert error(resp, 503)["code"] == "busy" and int(resp.headers["retry-after"]) >= 1
        assert _rows(files) == [] and _blob_files(test_settings) == []

    async def test_a_full_spool_directory_is_503_busy_and_frees_the_spooled_part(
        self, client: AsyncClient, test_settings, monkeypatch
    ) -> None:
        """The volume fills up while the upload arrives: part of it is in a file by then."""
        made = []

        class FullAfterTwoMiB:
            """The temporary file itself, on a volume with room for 2 MiB."""

            def __init__(self, **options) -> None:
                self.file = TemporaryFile(**options)
                self.size_when_full = 0
                made.append(self)

            def write(self, data: bytes) -> int:
                room = 2 * MIB - self.file.tell()
                if len(data) > room:
                    self.file.write(data[:room])
                    self.file.flush()
                    self.size_when_full = os.fstat(self.file.fileno()).st_size
                    raise OSError(errno.ENOSPC, "No space left on device")
                return self.file.write(data)

            def __getattr__(self, name: str):
                return getattr(self.file, name)

        monkeypatch.setattr(tempfile, "TemporaryFile", FullAfterTwoMiB)
        resp = await _post(client, b"a" * (3 * MIB))
        assert error(resp, 503)["code"] == "busy" and int(resp.headers["retry-after"]) >= 1
        assert _rows(files) == [] and _blob_files(test_settings) == []
        [spooled] = made
        assert spooled.size_when_full == 2 * MIB
        assert spooled.file.closed  # it has no name: closing it frees its room
        assert (await _post(client, b"a" * (MIB + MIB // 2))).status_code == 201  # the next one fits

    async def test_an_oversized_body_is_refused_before_it_is_parsed(
        self, client: AsyncClient, test_settings, monkeypatch
    ) -> None:
        from specivo_speech.api.upload_limits import MULTIPART_OVERHEAD

        monkeypatch.setattr(test_settings, "max_upload_bytes", 4)
        resp = await _post(client, b"a" * (MULTIPART_OVERHEAD + 64))
        assert error(resp, 413)["code"] == "too_large"
        assert resp.headers["connection"] == "close"
        assert resp.json()["request_id"] == resp.headers["x-request-id"]
        assert _rows(files) == [] and _blob_files(test_settings) == []

    async def test_a_failed_insert_removes_the_content(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        from specivo_speech.api.v1.services import files as service

        def broken(*args, **kwargs):
            raise RuntimeError("constraint")

        monkeypatch.setattr(service._Create, "_insert", broken)
        with pytest.raises(RuntimeError):
            await _post(client)
        assert _blob_files(test_settings) == []
        assert _rows(idempotency_keys) == []

    async def test_a_broken_connection_at_commit_keeps_the_content(
        self, client: AsyncClient, test_settings, monkeypatch
    ) -> None:
        """Whether the row committed is unknown: the content stays (a row may point to it)."""
        from sqlalchemy.exc import DBAPIError

        from specivo_speech.api.v1.services import files as service

        def broken(*args, **kwargs):
            raise DBAPIError("COMMIT", {}, Exception("server closed the connection"), connection_invalidated=True)

        monkeypatch.setattr(service._Create, "_insert", broken)
        with pytest.raises(DBAPIError):
            await _post(client, b"spoken")
        assert [p.read_bytes() for p in _blob_files(test_settings)] == [b"spoken"]


class TestRead:
    async def test_get(self, client: AsyncClient) -> None:
        file = await upload(client)
        resp = await client.get(f"/v1/files/{file['id']}", headers=auth_headers())
        assert (resp.status_code, resp.json()) == (200, file)

    async def test_unknown_and_malformed_ids(self, client: AsyncClient) -> None:
        assert error(await client.get(f"/v1/files/{helpers.other_id()}", headers=auth_headers()), 404)["code"] == (
            "not_found"
        )
        assert field_codes(await client.get("/v1/files/nope", headers=auth_headers())) == [
            ("path", "file_id", "invalid_value")
        ]

    async def test_unknown_query_parameters_are_refused(self, client: AsyncClient) -> None:
        file = await upload(client)
        resp = await client.get(f"/v1/files/{file['id']}?expand=jobs", headers=auth_headers())
        assert field_codes(resp) == [("query", "expand", "unknown_field")]

    async def test_content_streams(self, client: AsyncClient) -> None:
        file = await upload(client)
        resp = await client.get(f"/v1/files/{file['id']}/content", headers=auth_headers())
        assert resp.status_code == 200 and resp.content == CONTENT
        assert resp.headers["content-type"] == "application/octet-stream"
        assert "attachment" in resp.headers["content-disposition"]

    async def test_content_redirect_on_a_local_store_streams(self, client: AsyncClient) -> None:
        file = await upload(client)
        resp = await client.get(f"/v1/files/{file['id']}/content?redirect=true", headers=auth_headers())
        assert resp.status_code == 200 and resp.content == CONTENT

    async def test_content_of_a_deleted_file(self, client: AsyncClient) -> None:
        file = await upload(client)
        assert (await client.delete(f"/v1/files/{file['id']}", headers=auth_headers())).status_code == 204
        resp = await client.get(f"/v1/files/{file['id']}/content", headers=auth_headers())
        assert error(resp, 409)["code"] == "file_deleted"


class TestList:
    async def test_newest_first_with_a_cursor(self, client: AsyncClient) -> None:
        ids = [(await upload(client, client_ref=f"r{i}"))["id"] for i in range(5)]
        first = (await client.get("/v1/files?limit=2", headers=auth_headers())).json()
        assert [f["id"] for f in first["data"]] == ids[:-3:-1]
        rest = (await client.get(f"/v1/files?limit=10&cursor={first['next_cursor']}", headers=auth_headers())).json()
        assert [f["id"] for f in rest["data"]] == ids[2::-1] and rest["next_cursor"] is None

    async def test_deleted_files_only_on_request(self, client: AsyncClient) -> None:
        kept, gone = (await upload(client))["id"], (await upload(client))["id"]
        await client.delete(f"/v1/files/{gone}", headers=auth_headers())
        default = (await client.get("/v1/files", headers=auth_headers())).json()["data"]
        assert [f["id"] for f in default] == [kept]
        deleted = (await client.get("/v1/files?status=deleted", headers=auth_headers())).json()["data"]
        assert [(f["id"], f["status"]) for f in deleted] == [(gone, "deleted")]

    async def test_by_client_ref(self, client: AsyncClient) -> None:
        await upload(client, client_ref="a")
        wanted = await upload(client, client_ref="b")
        data = (await client.get("/v1/files?client_ref=b", headers=auth_headers())).json()["data"]
        assert [f["id"] for f in data] == [wanted["id"]]

    async def test_a_cursor_with_other_filters_is_refused(self, client: AsyncClient) -> None:
        for _ in range(2):
            await upload(client, client_ref="a")
        cursor = (await client.get("/v1/files?limit=1&client_ref=a", headers=auth_headers())).json()["next_cursor"]
        resp = await client.get(f"/v1/files?limit=1&client_ref=b&cursor={cursor}", headers=auth_headers())
        assert error(resp, 400)["code"] == "bad_request"

    async def test_unknown_query_parameters_are_refused(self, client: AsyncClient) -> None:
        resp = await client.get("/v1/files?sort=asc", headers=auth_headers())
        assert field_codes(resp) == [("query", "sort", "unknown_field")]


class TestDelete:
    async def test_marks_deleted_and_removes_the_content(self, client: AsyncClient, test_settings) -> None:
        file = await upload(client)
        assert (await client.delete(f"/v1/files/{file['id']}", headers=auth_headers())).status_code == 204
        body = (await client.get(f"/v1/files/{file['id']}", headers=auth_headers())).json()
        assert body["status"] == "deleted" and body["deleted_at"] is not None
        assert _blob_files(test_settings) == []
        # again: nothing left to do
        assert (await client.delete(f"/v1/files/{file['id']}", headers=auth_headers())).status_code == 204

    async def test_a_file_a_queued_job_reads_is_in_use(self, client: AsyncClient) -> None:
        job = await create_job(client)
        resp = await client.delete(f"/v1/files/{job['input_file_id']}", headers=auth_headers())
        assert error(resp, 409)["code"] == "file_in_use"

    async def test_a_failed_blob_delete_still_deletes_the_file(self, client: AsyncClient, monkeypatch, caplog) -> None:
        from specivo_speech.blob.local import LocalBlobStore

        file = await upload(client)

        def broken(self, key):
            raise OSError("read-only file system")

        monkeypatch.setattr(LocalBlobStore, "_delete", broken)
        caplog.set_level("WARNING")
        deleted = await client.delete(f"/v1/files/{file['id']}", headers=auth_headers())
        assert deleted.status_code == 204
        assert (await client.get(f"/v1/files/{file['id']}", headers=auth_headers())).json()["status"] == "deleted"
        assert any("Could not remove a blob" in r.getMessage() for r in caplog.records)
        receipt = await client.get(
            f"/v1/deletion-receipts/{deleted.headers['deletion-receipt']}", headers=auth_headers()
        )
        assert (receipt.json()["blobs"], receipt.json()["blobs_removed"]) == (1, 0)


def _in_thread(fn, *args):
    """Run ``fn(conn, *args)`` in its own transaction on another thread; the future."""
    pool = ThreadPoolExecutor(1)

    def run():
        with begin() as conn:
            return fn(conn, *args)

    future = pool.submit(run)
    pool.shutdown(wait=False)
    return future


def _outcome(future):
    try:
        return future.result(timeout=10)
    except ApiError as exc:
        return exc.code


class TestDeleteRaces:
    """A file delete and a job that reads the file, at the same time: the file row lock
    (FOR UPDATE in the delete, FOR SHARE in the create and the retry) orders them."""

    async def test_a_delete_waits_for_a_job_being_created_and_then_refuses(self, client: AsyncClient, north) -> None:
        from specivo_speech.api.v1.services.files import _delete
        from specivo_speech.store.repos import files as file_repo
        from specivo_speech.store.repos import jobs as job_repo

        file_id = uuid.UUID((await upload(client))["id"])
        with begin() as creating:
            assert file_repo.get(creating, north.context, file_id, lock="share") is not None
            deleting = _in_thread(_delete, north.context, file_id)
            await asyncio.sleep(0.3)
            assert not deleting.done()  # waits for the create's transaction
            job_repo.create(
                creating,
                north.context,
                job_repo.NewJob(id=new_id(), request={}, input_file_id=file_id, trace_parent=None),
            )
        assert _outcome(deleting) == "file_in_use"

    async def test_a_create_waits_for_a_delete_and_then_refuses(self, client: AsyncClient, north) -> None:
        from specivo_speech.api.v1.services.files import readable
        from specivo_speech.store.repos import files as file_repo

        file_id = uuid.UUID((await upload(client))["id"])
        with begin() as deleting:
            assert file_repo.get(deleting, north.context, file_id, lock="update") is not None
            creating = _in_thread(lambda c: readable(file_repo.get(c, north.context, file_id, lock="share")))
            await asyncio.sleep(0.3)
            assert not creating.done()
            file_repo.mark_deleted(deleting, north.context, file_id)
        assert _outcome(creating) == "file_deleted"

    async def test_a_delete_waits_for_a_retry_and_then_refuses(self, client: AsyncClient, north, test_settings) -> None:
        from specivo_speech.api.v1.services.files import _delete
        from specivo_speech.api.v1.services.jobs import _retry

        job = await create_job(client)
        helpers.fail(helpers.claim())
        with begin() as retrying:
            assert _retry(retrying, north.context, uuid.UUID(job["id"]), test_settings, None).status == "queued"
            deleting = _in_thread(_delete, north.context, uuid.UUID(job["input_file_id"]))
            await asyncio.sleep(0.3)
            assert not deleting.done()
        assert _outcome(deleting) == "file_in_use"


class TestContent:
    async def test_the_blob_is_opened_only_when_the_body_is_sent(self, north, test_settings, client) -> None:
        from specivo_speech.api.v1.services import files as service

        file = await upload(client)
        opened: list[str] = []
        store = helpers.store_of(test_settings)
        real_open = type(store.for_tenant(north.context)).open

        def tracking(self, key):
            opened.append(key)
            return real_open(self, key)

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(type(store.for_tenant(north.context)), "open", tracking)
            content = await service.content(north.context, uuid.UUID(file["id"]), store, redirect=False)
            assert opened == []
            assert content.chunks is not None
            assert b"".join([c async for c in content.chunks]) == CONTENT
        assert len(opened) == 1


class TestTenantIsolation:
    """Another tenant's file is "not found", exactly like an unknown id."""

    @pytest.mark.parametrize(("method", "suffix"), [("get", ""), ("get", "/content"), ("delete", "")])
    async def test_another_tenants_file_is_404(self, client: AsyncClient, method: str, suffix: str) -> None:
        file = await upload(client)
        resp = await client.request(method, f"/v1/files/{file['id']}{suffix}", headers=other_headers())
        assert error(resp, 404)["code"] == "not_found"

    async def test_lists_are_per_tenant(self, client: AsyncClient) -> None:
        await upload(client)
        assert (await client.get("/v1/files", headers=other_headers())).json()["data"] == []

    async def test_a_job_on_another_tenants_file_is_404(self, client: AsyncClient) -> None:
        from tests.v1 import transcribe

        file = await upload(client)
        assert error(await transcribe(client, file["id"], headers=other_headers()), 404)["code"] == "not_found"


@pytest.mark.s3
class TestOnS3:
    async def test_upload_download_redirect_delete(self, client: AsyncClient, s3_client, tmp_path) -> None:
        import httpx

        from specivo_speech.api.blobs import get_blob_store
        from specivo_speech.api.main import app
        from tests.conftest import make_s3_store

        store = make_s3_store(s3_client, scratch_dir=tmp_path)
        app.dependency_overrides[get_blob_store] = lambda: store
        file = await upload(client)
        (row,) = _rows(files)
        assert store.read_bytes(row["blob_key"]) == CONTENT
        streamed = await client.get(f"/v1/files/{file['id']}/content", headers=auth_headers())
        assert streamed.content == CONTENT
        redirect = await client.get(f"/v1/files/{file['id']}/content?redirect=true", headers=auth_headers())
        assert redirect.status_code == 302
        fetched = httpx.get(redirect.headers["location"])
        assert fetched.content == CONTENT and "attachment" in fetched.headers["content-disposition"]
        assert (await client.delete(f"/v1/files/{file['id']}", headers=auth_headers())).status_code == 204
        assert list(store.list("")) == []

    async def test_too_large_leaves_nothing_in_the_bucket(
        self, client: AsyncClient, s3_client, test_settings, tmp_path, monkeypatch
    ) -> None:
        from specivo_speech.api.blobs import get_blob_store
        from specivo_speech.api.main import app
        from tests.conftest import make_s3_store

        store = make_s3_store(s3_client, scratch_dir=tmp_path)
        app.dependency_overrides[get_blob_store] = lambda: store
        monkeypatch.setattr(test_settings, "max_upload_bytes", 4)
        assert (await _post(client, b"too long")).status_code == 413
        assert list(store.list("")) == []

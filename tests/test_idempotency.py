"""``Idempotency-Key`` on ``POST /v1/files`` and ``POST /v1/transcriptions``: replays, reuse,
keys in progress, take-over of an expired lock, release after an error."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import idempotency
from specivo_speech.store.tables import files, idempotency_keys, jobs
from specivo_speech.store.types import utc_after
from tests.conftest import Tenant, auth_headers, other_headers
from tests.v1 import CONTENT, error, upload

# Also run through PgBouncer (make test-pgbouncer) and on SQLite (SPEECH_TEST_DB=sqlite).
pytestmark = [pytest.mark.pgbouncer, pytest.mark.both_dialects]


def _h(key: str, headers: dict[str, str] | None = None) -> dict[str, str]:
    return {**(headers or auth_headers()), "Idempotency-Key": key}


def _keys() -> list[dict]:
    with guard.unguarded(), begin() as conn:
        return [dict(r) for r in conn.execute(select(idempotency_keys)).mappings()]


def _count(table) -> int:
    with guard.unguarded(), begin() as conn:
        return len(conn.execute(select(table.c.id)).all())


async def _upload(client: AsyncClient, key: str, content: bytes = CONTENT, headers=None, **data: str):
    return await client.post(
        "/v1/files", data=data, files={"file": ("t.mp3", content, "audio/mpeg")}, headers=_h(key, headers)
    )


def _hold(tenant: Tenant, operation: str, key: str, lock_secs: float = 60) -> uuid.UUID:
    """Claim the key as another request still running would."""
    token = uuid.uuid4()
    with begin() as conn:
        outcome = idempotency.claim(
            conn, tenant.context, idempotency.KeyRef(operation, key), idempotency.NewClaim("x", token, lock_secs, 600)
        )
    assert outcome.claimed
    return token


class TestFiles:
    async def test_a_replay_answers_the_same_file_and_stores_nothing_more(self, client: AsyncClient) -> None:
        first = await _upload(client, "upload-1")
        assert first.status_code == 201 and "idempotency-replayed" not in first.headers
        again = await _upload(client, "upload-1")
        assert again.status_code == 201
        assert again.headers["idempotency-replayed"] == "true"
        assert again.headers["location"] == first.headers["location"]
        assert again.json() == first.json()
        assert _count(files) == 1
        (row,) = _keys()
        assert (row["state"], row["operation"], row["resource_type"], row["response_status"]) == (
            "completed",
            "files.create",
            "file",
            201,
        )
        assert row["lock_token"] is None

    async def test_a_replay_renders_the_file_as_it_is_now(self, client: AsyncClient) -> None:
        first = (await _upload(client, "upload-1")).json()
        await client.delete(f"/v1/files/{first['id']}", headers=auth_headers())
        again = await _upload(client, "upload-1")
        assert (again.status_code, again.json()["status"]) == (201, "deleted")

    async def test_the_same_key_with_other_content_is_reused(self, client: AsyncClient) -> None:
        await _upload(client, "upload-1")
        assert error(await _upload(client, "upload-1", b"other words"), 409)["code"] == "idempotency_key_reused"
        assert error(await _upload(client, "upload-1", client_ref="x"), 409)["code"] == "idempotency_key_reused"
        assert _count(files) == 1

    async def test_keys_are_per_tenant(self, client: AsyncClient) -> None:
        north = (await _upload(client, "shared")).json()
        south = await _upload(client, "shared", headers=other_headers())
        assert south.status_code == 201 and "idempotency-replayed" not in south.headers
        assert south.json()["id"] != north["id"]

    async def test_a_key_in_progress_is_409_before_the_body(self, client: AsyncClient, north: Tenant) -> None:
        _hold(north, "files.create", "busy")
        resp = await _upload(client, "busy")
        found = error(resp, 409)
        assert (found["code"], found["retryable"]) == ("idempotency_key_in_progress", True)
        assert resp.headers["retry-after"] and resp.headers["connection"] == "close"
        assert _count(files) == 0

    async def test_an_expired_lock_is_taken_over(self, client: AsyncClient, north: Tenant) -> None:
        token = _hold(north, "files.create", "stale")
        with guard.unguarded(), begin() as conn:
            conn.execute(update(idempotency_keys).values(locked_until=utc_after(-1)))
        resp = await _upload(client, "stale")
        assert resp.status_code == 201 and "idempotency-replayed" not in resp.headers
        (row,) = _keys()
        assert row["state"] == "completed" and row["lock_token"] is None
        # the request that lost the key can no longer complete or release it
        with begin() as conn:
            ref = idempotency.KeyRef("files.create", "stale")
            assert not idempotency.release(conn, north.context, ref, lock_token=token)
        assert _keys()[0]["state"] == "completed"

    async def test_an_error_frees_the_key(self, client: AsyncClient, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "max_upload_bytes", 4)
        assert (await _upload(client, "retry-me", b"too long")).status_code == 413
        assert _keys() == []
        monkeypatch.setattr(test_settings, "max_upload_bytes", 1024)
        assert (await _upload(client, "retry-me", b"too long")).status_code == 201

    @pytest.mark.pg_only  # a second transaction inside the first
    async def test_a_key_taken_over_while_the_request_ran_answers_as_a_second_request(
        self, client: AsyncClient, north: Tenant, monkeypatch
    ) -> None:
        """The first request's lock ran out and a second one took the key and finished; the
        first rolls back its insert and answers as the second would (a replay)."""
        from specivo_speech.api.v1.services import files as service

        real = service._Create._insert

        def overtaken(self, conn, tenant, stored, fields, request_hash):
            with guard.unguarded(), begin() as other:
                other.execute(
                    update(idempotency_keys).values(
                        lock_token=None,
                        locked_until=None,
                        state="completed",
                        request_hash=request_hash,
                        resource_type="file",
                        resource_id=winner,
                        response_status=201,
                    )
                )
            return real(self, conn, tenant, stored, fields, request_hash)

        winner = uuid.UUID((await upload(client))["id"])
        monkeypatch.setattr(service._Create, "_insert", overtaken)
        resp = await _upload(client, "raced")
        assert resp.status_code == 201 and resp.headers["idempotency-replayed"] == "true"
        assert resp.json()["id"] == str(winner)
        assert _count(files) == 1

    @pytest.mark.parametrize("key", ["", "with space", "x" * 201, "tab\there"])
    async def test_malformed_keys(self, client: AsyncClient, key: str) -> None:
        resp = await _upload(client, key)
        assert resp.status_code == 422
        assert resp.json()["error"]["fields"][0]["location"] == "header"


class TestTranscriptions:
    async def _create(self, client: AsyncClient, key: str, file_id: str, **options):
        return await client.post("/v1/transcriptions", json={"file_id": file_id, **options}, headers=_h(key))

    async def test_a_replay_answers_202_with_the_job_now(self, client: AsyncClient) -> None:
        file = await upload(client)
        first = await self._create(client, "job-1", file["id"])
        assert first.status_code == 202
        await client.post(f"/v1/jobs/{first.json()['id']}/cancel", headers=auth_headers())
        again = await self._create(client, "job-1", file["id"])
        assert again.status_code == 202 and again.headers["idempotency-replayed"] == "true"
        assert again.headers["location"] == first.headers["location"]
        assert again.json()["status"] == "cancelled"
        assert _count(jobs) == 1

    async def test_a_deleted_job_replays_as_404(self, client: AsyncClient) -> None:
        file = await upload(client)
        job = (await self._create(client, "job-1", file["id"])).json()
        await client.post(f"/v1/jobs/{job['id']}/cancel", headers=auth_headers())
        await client.delete(f"/v1/jobs/{job['id']}", headers=auth_headers())
        assert error(await self._create(client, "job-1", file["id"]), 404)["code"] == "not_found"

    async def test_different_options_reuse_the_key(self, client: AsyncClient) -> None:
        file = await upload(client)
        await self._create(client, "job-1", file["id"])
        resp = await self._create(client, "job-1", file["id"], language="en")
        assert error(resp, 409)["code"] == "idempotency_key_reused"

    async def test_keys_are_per_operation(self, client: AsyncClient) -> None:
        file = (await _upload(client, "same-key")).json()
        assert (await self._create(client, "same-key", file["id"])).status_code == 202

    async def test_a_422_frees_the_key(self, client: AsyncClient) -> None:
        file = await upload(client)
        refused = await self._create(
            client, "job-1", file["id"], models={"recognition": "gigaam-v4-ctc"}, language="th"
        )
        assert refused.status_code == 422
        assert _keys() == []
        assert (await self._create(client, "job-1", file["id"])).status_code == 202

    async def test_a_multipart_replay(self, client: AsyncClient) -> None:
        async def post():
            return await client.post(
                "/v1/transcriptions",
                files={"file": ("t.mp3", CONTENT, "audio/mpeg")},
                headers=_h("one-call"),
            )

        first, again = await post(), await post()
        assert (first.status_code, again.status_code) == (202, 202)
        assert again.headers["idempotency-replayed"] == "true" and again.json()["id"] == first.json()["id"]
        assert _count(files) == _count(jobs) == 1


class TestRaces:
    async def test_two_json_creates_with_the_same_key_make_one_job(self, client: AsyncClient) -> None:
        file = await upload(client)

        async def create():
            body = {"file_id": file["id"]}
            return await client.post("/v1/transcriptions", json=body, headers=_h("together"))

        answers = await asyncio.gather(create(), create())
        assert sorted(r.status_code for r in answers) in ([202, 202], [202, 409])
        assert _count(jobs) == 1
        ids = {r.json()["id"] for r in answers if r.status_code == 202}
        assert len(ids) == 1

    async def test_the_lock_is_renewed_while_an_upload_is_slow(
        self, client: AsyncClient, north: Tenant, test_settings, monkeypatch
    ) -> None:
        """The lock (1 s here) would run out during a 1.5 s store; renewal keeps it ours."""
        from specivo_speech.api.v1.services import files as service

        monkeypatch.setattr(test_settings, "idempotency_lock_secs", 1)
        monkeypatch.setattr(test_settings, "idempotency_lock_renew_secs", 0.2)
        real = service.store_upload
        held_during: list[bool] = []

        def held() -> bool:
            with begin() as conn:
                return idempotency.is_held(conn, north.context, idempotency.KeyRef("files.create", "slow"))

        async def slow(*args, **kwargs):
            await asyncio.sleep(1.5)
            # In a thread: on the loop's own it would wait for the write lock of a renewal that
            # only the loop can finish.
            held_during.append(await asyncio.to_thread(held))
            return await real(*args, **kwargs)

        monkeypatch.setattr(service, "store_upload", slow)
        assert (await _upload(client, "slow")).status_code == 201
        assert held_during == [True]

    async def test_a_key_that_vanishes_while_claiming_is_claimed_again(self, client: AsyncClient, monkeypatch) -> None:
        from specivo_speech.api.v1 import idempotency as api_idem

        real = api_idem.repo.claim
        calls: list[int] = []

        def vanishing_once(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise LookupError("idempotency key vanished while claiming")
            return real(*args, **kwargs)

        monkeypatch.setattr(api_idem.repo, "claim", vanishing_once)
        assert (await _upload(client, "swept")).status_code == 201
        assert len(calls) == 2

    async def test_a_key_that_keeps_vanishing_is_409_in_progress(self, client: AsyncClient, monkeypatch) -> None:
        from specivo_speech.api.v1 import idempotency as api_idem

        def vanishing(*args, **kwargs):
            raise LookupError("idempotency key vanished while claiming")

        monkeypatch.setattr(api_idem.repo, "claim", vanishing)
        resp = await _upload(client, "swept")
        assert error(resp, 409)["code"] == "idempotency_key_in_progress"
        assert _count(files) == 0


def test_expired_keys_are_swept(north: Tenant) -> None:
    _hold(north, "files.create", "old")
    with guard.unguarded(), begin() as conn:
        conn.execute(update(idempotency_keys).values(expires_at=utc_after(-1)))
    with begin() as conn:
        assert idempotency.delete_expired(conn, limit=100) == 1
    assert _keys() == []


def test_the_retention_sweep_purges_expired_keys(north: Tenant, tmp_path) -> None:
    from specivo_speech.blob.local import LocalBlobStore
    from specivo_speech.core.settings import RetentionSettings
    from specivo_speech.housekeeper.retention import RetentionSweeper

    for key in ("a", "b", "c"):
        _hold(north, "files.create", key)
    with guard.unguarded(), begin() as conn:
        conn.execute(update(idempotency_keys).where(idempotency_keys.c.key != "c").values(expires_at=utc_after(-1)))
    sweeper = RetentionSweeper(LocalBlobStore(tmp_path), RetentionSettings().retention_limits(), batch=1)
    sweeper.steps = lambda: [("idempotency_keys", sweeper._idempotency_keys)]
    report = sweeper.run_once()
    assert report.idempotency_keys == 2
    assert [k["key"] for k in _keys()] == ["c"]

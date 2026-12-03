"""Tests for speakers and persons API endpoints."""

import os
import tempfile
import uuid

from httpx import AsyncClient

from specivo_speech.api.models import SpeakerSample
from tests.conftest import auth_headers, create_queue, upload_file

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def create_person(client: AsyncClient, name: str | None = None, notes: str | None = None) -> dict:
    """Create a person and return the response JSON."""
    payload: dict = {"name": name or f"person-{uuid.uuid4().hex[:8]}"}
    if notes is not None:
        payload["notes"] = notes
    resp = await client.post("/api/v1/persons", json=payload, headers=auth_headers())
    assert resp.status_code == 201, resp.text
    return resp.json()


async def insert_sample(
    db_session,
    file_id: str,
    speaker_label: str = "SPEAKER_00",
    sample_index: int = 0,
    stored_path: str = "/tmp/test-samples/fake.mp3",
    start_sec: float = 1.0,
    end_sec: float = 5.0,
    duration_sec: float = 4.0,
    file_size_bytes: int = 1000,
    person_id: uuid.UUID | None = None,
) -> SpeakerSample:
    """Insert a SpeakerSample row directly into the DB and return the ORM instance."""
    sample = SpeakerSample(
        id=uuid.uuid4(),
        file_id=uuid.UUID(file_id),
        speaker_label=speaker_label,
        sample_index=sample_index,
        stored_path=stored_path,
        start_sec=start_sec,
        end_sec=end_sec,
        duration_sec=duration_sec,
        file_size_bytes=file_size_bytes,
        person_id=person_id,
    )
    db_session.add(sample)
    await db_session.commit()
    await db_session.refresh(sample)
    return sample


# ---------------------------------------------------------------------------
# POST /api/v1/persons
# ---------------------------------------------------------------------------


class TestCreatePerson:
    async def test_create_person_returns_201(self, client: AsyncClient):
        resp = await client.post(
            "/api/v1/persons",
            json={"name": "Alice"},
            headers=auth_headers(),
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "Alice"
        assert "id" in data
        assert data["notes"] is None
        assert data["external_id"] is None

    async def test_create_person_with_notes(self, client: AsyncClient):
        resp = await client.post(
            "/api/v1/persons",
            json={"name": "Bob", "notes": "Main narrator"},
            headers=auth_headers(),
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["name"] == "Bob"
        assert data["notes"] == "Main narrator"

    async def test_create_person_duplicate_name_returns_409(self, client: AsyncClient):
        await client.post(
            "/api/v1/persons",
            json={"name": "Charlie"},
            headers=auth_headers(),
        )
        resp = await client.post(
            "/api/v1/persons",
            json={"name": "Charlie"},
            headers=auth_headers(),
        )
        assert resp.status_code == 409
        assert "already exists" in resp.json()["detail"]

    async def test_create_person_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.post("/api/v1/persons", json={"name": "Eve"})
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /api/v1/persons
# ---------------------------------------------------------------------------


class TestListPersons:
    async def test_list_persons_empty(self, client: AsyncClient):
        resp = await client.get("/api/v1/persons", headers=auth_headers())
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_list_persons_with_entries(self, client: AsyncClient):
        await create_person(client, name="Zara")
        await create_person(client, name="Amir")

        resp = await client.get("/api/v1/persons", headers=auth_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 2
        # Router orders by name
        assert data[0]["name"] == "Amir"
        assert data[1]["name"] == "Zara"

    async def test_list_persons_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.get("/api/v1/persons")
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /api/v1/persons/{id}
# ---------------------------------------------------------------------------


class TestGetPerson:
    async def test_get_person_no_samples(self, client: AsyncClient):
        person = await create_person(client, name="Dana")
        resp = await client.get(f"/api/v1/persons/{person['id']}", headers=auth_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == person["id"]
        assert data["name"] == "Dana"
        assert data["samples"] == []

    async def test_get_person_with_samples(self, client: AsyncClient, db_session):
        person = await create_person(client, name="Speaker One")
        await create_queue(client, "spk-q")
        file_data = await upload_file(client, "spk-q")
        file_id = file_data["file_id"]

        await insert_sample(
            db_session,
            file_id=file_id,
            person_id=uuid.UUID(person["id"]),
        )

        resp = await client.get(f"/api/v1/persons/{person['id']}", headers=auth_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["samples"]) == 1
        assert data["samples"][0]["speaker_label"] == "SPEAKER_00"
        assert data["samples"][0]["person_id"] == person["id"]

    async def test_get_person_not_found(self, client: AsyncClient):
        resp = await client.get(f"/api/v1/persons/{uuid.uuid4()}", headers=auth_headers())
        assert resp.status_code == 404
        assert "not found" in resp.json()["detail"].lower()

    async def test_get_person_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.get(f"/api/v1/persons/{uuid.uuid4()}")
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# PATCH /api/v1/persons/{id}
# ---------------------------------------------------------------------------


class TestUpdatePerson:
    async def test_update_person_name(self, client: AsyncClient):
        person = await create_person(client, name="Old Name")
        resp = await client.patch(
            f"/api/v1/persons/{person['id']}",
            json={"name": "New Name"},
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "New Name"

    async def test_update_person_notes(self, client: AsyncClient):
        person = await create_person(client, name="Note Target")
        resp = await client.patch(
            f"/api/v1/persons/{person['id']}",
            json={"notes": "Updated notes here"},
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["notes"] == "Updated notes here"

    async def test_update_person_partial_fields(self, client: AsyncClient):
        person = await create_person(client, name="Partial Target", notes="original note")
        resp = await client.patch(
            f"/api/v1/persons/{person['id']}",
            json={"notes": "changed note"},
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        # Name unchanged, notes updated
        assert data["name"] == "Partial Target"
        assert data["notes"] == "changed note"

    async def test_update_person_not_found(self, client: AsyncClient):
        resp = await client.patch(
            f"/api/v1/persons/{uuid.uuid4()}",
            json={"name": "Ghost"},
            headers=auth_headers(),
        )
        assert resp.status_code == 404

    async def test_update_person_duplicate_name_returns_409(self, client: AsyncClient):
        await create_person(client, name="Existing Person")
        person2 = await create_person(client, name="Another Person")

        resp = await client.patch(
            f"/api/v1/persons/{person2['id']}",
            json={"name": "Existing Person"},
            headers=auth_headers(),
        )
        assert resp.status_code == 409
        assert "already exists" in resp.json()["detail"]

    async def test_update_person_same_name_no_conflict(self, client: AsyncClient):
        """PATCHing with the same name the person already has should succeed."""
        person = await create_person(client, name="Unique Name")
        resp = await client.patch(
            f"/api/v1/persons/{person['id']}",
            json={"name": "Unique Name"},
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "Unique Name"


# ---------------------------------------------------------------------------
# DELETE /api/v1/persons/{id}
# ---------------------------------------------------------------------------


class TestDeletePerson:
    async def test_delete_person_returns_204(self, client: AsyncClient):
        person = await create_person(client, name="To Be Deleted")
        resp = await client.delete(f"/api/v1/persons/{person['id']}", headers=auth_headers())
        assert resp.status_code == 204

    async def test_delete_person_is_gone_afterwards(self, client: AsyncClient):
        person = await create_person(client, name="Disposable")
        await client.delete(f"/api/v1/persons/{person['id']}", headers=auth_headers())

        resp = await client.get(f"/api/v1/persons/{person['id']}", headers=auth_headers())
        assert resp.status_code == 404

    async def test_delete_person_not_found(self, client: AsyncClient):
        resp = await client.delete(f"/api/v1/persons/{uuid.uuid4()}", headers=auth_headers())
        assert resp.status_code == 404

    async def test_delete_person_nullifies_sample_person_id(self, client: AsyncClient, db_session):
        """Linked samples must have person_id set to NULL after person deletion."""
        person = await create_person(client, name="Will Be Deleted")
        await create_queue(client, "del-person-q")
        file_data = await upload_file(client, "del-person-q")
        file_id = file_data["file_id"]

        sample = await insert_sample(
            db_session,
            file_id=file_id,
            person_id=uuid.UUID(person["id"]),
        )
        sample_id = str(sample.id)

        await client.delete(f"/api/v1/persons/{person['id']}", headers=auth_headers())

        # Verify the file speakers endpoint reflects cleared person_id
        resp = await client.get(f"/api/v1/files/{file_id}/speakers", headers=auth_headers())
        assert resp.status_code == 200
        speakers = resp.json()["speakers"]
        assert len(speakers) == 1
        assert speakers[0]["person"] is None
        assert speakers[0]["samples"][0]["id"] == sample_id


# ---------------------------------------------------------------------------
# GET /api/v1/files/{file_id}/speakers
# ---------------------------------------------------------------------------


class TestGetFileSpeakers:
    async def test_file_speakers_empty(self, client: AsyncClient):
        await create_queue(client, "speakers-empty-q")
        file_data = await upload_file(client, "speakers-empty-q")
        file_id = file_data["file_id"]

        resp = await client.get(f"/api/v1/files/{file_id}/speakers", headers=auth_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert data["file_id"] == file_id
        assert data["speakers"] == []

    async def test_file_speakers_with_samples(self, client: AsyncClient, db_session):
        await create_queue(client, "speakers-samples-q")
        file_data = await upload_file(client, "speakers-samples-q")
        file_id = file_data["file_id"]

        await insert_sample(db_session, file_id=file_id, speaker_label="SPEAKER_00", sample_index=0)
        await insert_sample(db_session, file_id=file_id, speaker_label="SPEAKER_00", sample_index=1)
        await insert_sample(db_session, file_id=file_id, speaker_label="SPEAKER_01", sample_index=0)

        resp = await client.get(f"/api/v1/files/{file_id}/speakers", headers=auth_headers())
        assert resp.status_code == 200
        data = resp.json()
        assert data["file_id"] == file_id

        speakers = data["speakers"]
        assert len(speakers) == 2

        labels = [s["speaker_label"] for s in speakers]
        assert "SPEAKER_00" in labels
        assert "SPEAKER_01" in labels

        spk00 = next(s for s in speakers if s["speaker_label"] == "SPEAKER_00")
        assert len(spk00["samples"]) == 2

    async def test_file_speakers_with_assigned_person(self, client: AsyncClient, db_session):
        person = await create_person(client, name="Known Speaker")
        await create_queue(client, "speakers-person-q")
        file_data = await upload_file(client, "speakers-person-q")
        file_id = file_data["file_id"]

        await insert_sample(
            db_session,
            file_id=file_id,
            speaker_label="SPEAKER_00",
            person_id=uuid.UUID(person["id"]),
        )

        resp = await client.get(f"/api/v1/files/{file_id}/speakers", headers=auth_headers())
        assert resp.status_code == 200
        speakers = resp.json()["speakers"]
        assert len(speakers) == 1
        assert speakers[0]["person"] is not None
        assert speakers[0]["person"]["name"] == "Known Speaker"

    async def test_file_speakers_unknown_file_returns_404(self, client: AsyncClient):
        resp = await client.get(f"/api/v1/files/{uuid.uuid4()}/speakers", headers=auth_headers())
        assert resp.status_code == 404
        assert "not found" in resp.json()["detail"].lower()

    async def test_file_speakers_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.get(f"/api/v1/files/{uuid.uuid4()}/speakers")
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# POST /api/v1/speakers/samples/{id}/assign
# ---------------------------------------------------------------------------


class TestAssignSampleToPerson:
    async def test_assign_person_to_sample(self, client: AsyncClient, db_session):
        person = await create_person(client, name="Assignee")
        await create_queue(client, "assign-q")
        file_data = await upload_file(client, "assign-q")
        file_id = file_data["file_id"]

        sample = await insert_sample(db_session, file_id=file_id)

        resp = await client.post(
            f"/api/v1/speakers/samples/{sample.id}/assign",
            json={"person_id": person["id"]},
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["id"] == str(sample.id)
        assert data["person_id"] == person["id"]

    async def test_assign_missing_sample_returns_404(self, client: AsyncClient):
        person = await create_person(client, name="Any Person")
        resp = await client.post(
            f"/api/v1/speakers/samples/{uuid.uuid4()}/assign",
            json={"person_id": person["id"]},
            headers=auth_headers(),
        )
        assert resp.status_code == 404
        assert "sample not found" in resp.json()["detail"].lower()

    async def test_assign_missing_person_returns_404(self, client: AsyncClient, db_session):
        await create_queue(client, "assign-no-person-q")
        file_data = await upload_file(client, "assign-no-person-q")
        sample = await insert_sample(db_session, file_id=file_data["file_id"])

        resp = await client.post(
            f"/api/v1/speakers/samples/{sample.id}/assign",
            json={"person_id": str(uuid.uuid4())},
            headers=auth_headers(),
        )
        assert resp.status_code == 404
        assert "person not found" in resp.json()["detail"].lower()

    async def test_assign_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.post(
            f"/api/v1/speakers/samples/{uuid.uuid4()}/assign",
            json={"person_id": str(uuid.uuid4())},
        )
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# DELETE /api/v1/speakers/samples/{id}
# ---------------------------------------------------------------------------


class TestDeleteSample:
    async def test_delete_sample_returns_204(self, client: AsyncClient, db_session):
        await create_queue(client, "del-sample-q")
        file_data = await upload_file(client, "del-sample-q")
        sample = await insert_sample(db_session, file_id=file_data["file_id"])

        resp = await client.delete(f"/api/v1/speakers/samples/{sample.id}", headers=auth_headers())
        assert resp.status_code == 204

    async def test_delete_sample_removes_from_file_speakers(self, client: AsyncClient, db_session):
        await create_queue(client, "del-sample-verify-q")
        file_data = await upload_file(client, "del-sample-verify-q")
        file_id = file_data["file_id"]
        sample = await insert_sample(db_session, file_id=file_id)

        await client.delete(f"/api/v1/speakers/samples/{sample.id}", headers=auth_headers())

        resp = await client.get(f"/api/v1/files/{file_id}/speakers", headers=auth_headers())
        assert resp.status_code == 200
        assert resp.json()["speakers"] == []

    async def test_delete_sample_not_found(self, client: AsyncClient):
        resp = await client.delete(f"/api/v1/speakers/samples/{uuid.uuid4()}", headers=auth_headers())
        assert resp.status_code == 404
        assert "not found" in resp.json()["detail"].lower()

    async def test_delete_sample_removes_stored_file(self, client: AsyncClient, db_session):
        """If stored_path exists on disk, it should be removed on sample deletion."""
        await create_queue(client, "del-sample-disk-q")
        file_data = await upload_file(client, "del-sample-disk-q")

        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
            tf.write(b"fake audio")
            disk_path = tf.name

        try:
            sample = await insert_sample(
                db_session,
                file_id=file_data["file_id"],
                stored_path=disk_path,
            )
            assert os.path.exists(disk_path)

            await client.delete(f"/api/v1/speakers/samples/{sample.id}", headers=auth_headers())
            assert not os.path.exists(disk_path)
        finally:
            if os.path.exists(disk_path):
                os.unlink(disk_path)

    async def test_delete_sample_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.delete(f"/api/v1/speakers/samples/{uuid.uuid4()}")
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /api/v1/speakers/samples/{id}/audio
# ---------------------------------------------------------------------------


class TestGetSampleAudio:
    async def test_audio_full_download(self, client: AsyncClient, db_session):
        await create_queue(client, "audio-full-q")
        file_data = await upload_file(client, "audio-full-q")

        audio_content = b"\xff\xfb\x90\x00" + b"\x00" * 100  # minimal fake MP3 header
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
            tf.write(audio_content)
            disk_path = tf.name

        try:
            sample = await insert_sample(
                db_session,
                file_id=file_data["file_id"],
                stored_path=disk_path,
                file_size_bytes=len(audio_content),
            )

            resp = await client.get(f"/api/v1/speakers/samples/{sample.id}/audio", headers=auth_headers())
            assert resp.status_code == 200
            assert resp.headers["content-type"] == "audio/mpeg"
            assert resp.content == audio_content
            assert "Accept-Ranges" in resp.headers
        finally:
            os.unlink(disk_path)

    async def test_audio_range_request(self, client: AsyncClient, db_session):
        await create_queue(client, "audio-range-q")
        file_data = await upload_file(client, "audio-range-q")

        audio_content = b"0123456789abcdef"  # 16 bytes, easy to reason about
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
            tf.write(audio_content)
            disk_path = tf.name

        try:
            sample = await insert_sample(
                db_session,
                file_id=file_data["file_id"],
                stored_path=disk_path,
                file_size_bytes=len(audio_content),
            )

            resp = await client.get(
                f"/api/v1/speakers/samples/{sample.id}/audio",
                headers={**auth_headers(), "Range": "bytes=4-9"},
            )
            assert resp.status_code == 206
            assert resp.content == b"456789"
            assert resp.headers["Content-Range"] == f"bytes 4-9/{len(audio_content)}"
            assert resp.headers["Content-Length"] == "6"
        finally:
            os.unlink(disk_path)

    async def test_audio_sample_not_found(self, client: AsyncClient):
        resp = await client.get(f"/api/v1/speakers/samples/{uuid.uuid4()}/audio", headers=auth_headers())
        assert resp.status_code == 404

    async def test_audio_file_missing_from_disk(self, client: AsyncClient, db_session):
        await create_queue(client, "audio-missing-q")
        file_data = await upload_file(client, "audio-missing-q")

        sample = await insert_sample(
            db_session,
            file_id=file_data["file_id"],
            stored_path="/tmp/nonexistent-sample-file.mp3",
        )

        resp = await client.get(f"/api/v1/speakers/samples/{sample.id}/audio", headers=auth_headers())
        assert resp.status_code == 404
        assert "missing" in resp.json()["detail"].lower()

    async def test_audio_invalid_range_returns_416(self, client: AsyncClient, db_session):
        await create_queue(client, "audio-416-q")
        file_data = await upload_file(client, "audio-416-q")

        audio_content = b"short"
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
            tf.write(audio_content)
            disk_path = tf.name

        try:
            sample = await insert_sample(
                db_session,
                file_id=file_data["file_id"],
                stored_path=disk_path,
                file_size_bytes=len(audio_content),
            )

            resp = await client.get(
                f"/api/v1/speakers/samples/{sample.id}/audio",
                headers={**auth_headers(), "Range": "invalid-range-header"},
            )
            assert resp.status_code == 416
        finally:
            os.unlink(disk_path)

    async def test_audio_requires_auth(self, unauth_client: AsyncClient):
        resp = await unauth_client.get(f"/api/v1/speakers/samples/{uuid.uuid4()}/audio")
        assert resp.status_code == 401

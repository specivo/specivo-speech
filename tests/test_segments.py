"""Tests for the segments API."""

import uuid

from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import auth_headers, create_queue, upload_file


async def _insert_segments(db: AsyncSession, file_id: uuid.UUID, count: int = 3):
    """Insert test segments directly into DB."""
    for i in range(count):
        await db.execute(
            text(
                "INSERT INTO segments (file_id, position, start_sec, end_sec, text, word_count, language, speaker)"
                " VALUES (:fid, :pos, :start, :end, :text, :wc, :lang, :spk)"
            ),
            {
                "fid": str(file_id),
                "pos": i,
                "start": float(i * 10),
                "end": float(i * 10 + 9),
                "text": f"Segment {i} text here",
                "wc": 4,
                "lang": "en",
                "spk": f"SPEAKER_{i % 2:02d}",
            },
        )
    await db.commit()


class TestListSegments:
    async def test_list_segments(self, client: AsyncClient, db_session: AsyncSession):
        q = await create_queue(client)
        f = await upload_file(client, q["name"])
        file_id = uuid.UUID(f["file_id"])

        await _insert_segments(db_session, file_id, 5)

        resp = await client.get(
            f"/api/v1/files/{file_id}/segments",
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 5
        assert data[0]["position"] == 0
        assert data[4]["position"] == 4

    async def test_list_segments_filter_speaker(self, client: AsyncClient, db_session: AsyncSession):
        q = await create_queue(client)
        f = await upload_file(client, q["name"])
        file_id = uuid.UUID(f["file_id"])

        await _insert_segments(db_session, file_id, 4)

        resp = await client.get(
            f"/api/v1/files/{file_id}/segments?speaker=SPEAKER_00",
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert all(s["speaker"] == "SPEAKER_00" for s in data)

    async def test_list_segments_file_not_found(self, client: AsyncClient):
        fake_id = uuid.uuid4()
        resp = await client.get(
            f"/api/v1/files/{fake_id}/segments",
            headers=auth_headers(),
        )
        assert resp.status_code == 404


class TestUpdateSegment:
    async def test_update_segment_human_text(self, client: AsyncClient, db_session: AsyncSession):
        q = await create_queue(client)
        f = await upload_file(client, q["name"])
        file_id = uuid.UUID(f["file_id"])

        await _insert_segments(db_session, file_id, 1)

        # Get the segment
        resp = await client.get(
            f"/api/v1/files/{file_id}/segments",
            headers=auth_headers(),
        )
        seg_id = resp.json()[0]["id"]

        # Update it
        resp = await client.patch(
            f"/api/v1/segments/{seg_id}",
            json={"human_text": "Corrected text", "reviewed": True},
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["human_text"] == "Corrected text"
        assert data["reviewed"] is True
        assert data["reviewed_at"] is not None

    async def test_update_segment_not_found(self, client: AsyncClient):
        fake_id = uuid.uuid4()
        resp = await client.patch(
            f"/api/v1/segments/{fake_id}",
            json={"notes": "test"},
            headers=auth_headers(),
        )
        assert resp.status_code == 404


class TestSegmentWords:
    async def test_words_only_when_asked(self, client: AsyncClient, db_session: AsyncSession):
        q = await create_queue(client)
        f = await upload_file(client, q["name"])
        file_id = uuid.UUID(f["file_id"])
        await db_session.execute(
            text(
                "INSERT INTO segments (file_id, position, start_sec, end_sec, text, text_raw, words)"
                " VALUES (:fid, 0, 1.0, 2.5, 'Good evening.', 'good evening', CAST(:words AS jsonb))"
            ),
            {"fid": str(file_id), "words": '[{"w": "Good", "start": 1.0, "end": 1.4, "conf": null}]'},
        )
        await db_session.commit()

        plain = (await client.get(f"/api/v1/files/{file_id}/segments", headers=auth_headers())).json()
        assert plain[0]["text_raw"] == "good evening"
        assert plain[0]["words"] is None

        full = (await client.get(f"/api/v1/files/{file_id}/segments?words=true", headers=auth_headers())).json()
        assert full[0]["words"] == [{"w": "Good", "start": 1.0, "end": 1.4, "conf": None}]

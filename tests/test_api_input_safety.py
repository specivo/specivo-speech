"""Client values that are echoed, filtered on or stored: no control characters, never in
a log line, a database refusal that is not retried; echoed field names stay short; one
tenant cannot hold every upload slot."""

from __future__ import annotations

import json
import logging

import pytest
from httpx import AsyncClient

from tests.conftest import Tenant, auth_headers
from tests.v1 import CONTENT, error, field_codes, transcribe, upload

MARKER = "marker-7f3a9c"


class TestControlCharacters:
    @pytest.mark.parametrize("value", ["a\x00b", "line\nbreak", "tab\there", "bell\x07", "del\x7f"])
    async def test_client_ref_in_a_json_body(self, client: AsyncClient, value: str) -> None:
        file = await upload(client)
        resp = await transcribe(client, file["id"], client_ref=value)
        assert field_codes(resp) == [("body", "client_ref", "invalid_value")]
        assert "control characters" in error(resp, 422)["fields"][0]["message"]

    async def test_client_ref_and_filename_in_a_form(self, client: AsyncClient) -> None:
        resp = await client.post(
            "/v1/files",
            data={"client_ref": "a\x00b", "filename": "name\r\n.mp3"},
            files={"file": ("t.mp3", CONTENT, "audio/mpeg")},
            headers=auth_headers(),
        )
        assert sorted(field_codes(resp)) == [
            ("form", "client_ref", "invalid_value"),
            ("form", "filename", "invalid_value"),
        ]

    @pytest.mark.parametrize("path", ["/v1/files", "/v1/jobs"])
    async def test_list_filters(self, client: AsyncClient, path: str) -> None:
        resp = await client.get(path, params={"client_ref": "a\x00b"}, headers=auth_headers())
        assert field_codes(resp) == [("query", "client_ref", "invalid_value")]
        resp = await client.get(path, params={"cursor": "a\nb"}, headers=auth_headers())
        assert field_codes(resp) == [("query", "cursor", "invalid_value")]

    @pytest.mark.parametrize(
        "metadata",
        [{"note": "a\x00b"}, {"a\x00": 1}, {"list": ["ok", {"deep": "x\x00"}]}],
        ids=["value", "key", "nested"],
    )
    async def test_nul_anywhere_in_metadata(self, client: AsyncClient, metadata: dict) -> None:
        file = await upload(client)
        resp = await transcribe(client, file["id"], metadata=metadata)
        assert field_codes(resp) == [("body", "metadata", "invalid_value")]

    async def test_other_text_in_metadata_is_kept(self, client: AsyncClient) -> None:
        file = await upload(client)
        metadata = {"note": "two\nlines\ttabbed", "th": "สวัสดี"}
        resp = await transcribe(client, file["id"], metadata=metadata)
        assert resp.status_code == 202 and resp.json()["metadata"] == metadata


class TestNeverLogged:
    async def test_a_marker_in_the_client_fields_reaches_no_log_line(
        self, client: AsyncClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """On every path: accepted, refused by validation, and filtered on."""
        caplog.set_level(logging.DEBUG)
        file = await upload(client, client_ref=MARKER, filename=f"{MARKER}.mp3")
        await transcribe(client, file["id"], client_ref=MARKER, metadata={MARKER: MARKER})
        await transcribe(client, file["id"], client_ref=f"{MARKER}\x00", metadata={"k": f"{MARKER}\x00"})
        await transcribe(client, file["id"], client_ref=MARKER * 50)  # too long
        await client.post(
            "/v1/transcriptions",
            data={"options": json.dumps({"client_ref": MARKER, "priority": 9})},
            files={"file": ("t.mp3", CONTENT, "audio/mpeg")},
            headers=auth_headers(),
        )
        for path in ("/v1/files", "/v1/jobs"):
            await client.get(path, params={"client_ref": MARKER}, headers=auth_headers())
            await client.get(path, params={"client_ref": f"{MARKER}\x00"}, headers=auth_headers())
            await client.get(path, params={"cursor": MARKER}, headers=auth_headers())
        assert not [r for r in _server_side(caplog) if MARKER in r.getMessage() or MARKER in str(r.exc_info)]

    async def test_a_value_the_database_refuses_is_400_not_retryable(
        self, client: AsyncClient, monkeypatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from sqlalchemy.exc import DataError

        from specivo_speech.api.v1.services import transcriptions

        def refused(*args, **kwargs):
            raise DataError(f"INSERT INTO jobs ... {MARKER}", {"client_ref": MARKER}, ValueError("NUL"))

        caplog.set_level(logging.DEBUG)
        file = await upload(client)
        monkeypatch.setattr(transcriptions, "_for_file", refused)
        found = error(await transcribe(client, file["id"]), 400)
        assert (found["code"], found["retryable"]) == ("bad_request", False)
        logged = _server_side(caplog)
        assert any("refused by the database" in r.getMessage() for r in logged)
        assert not [r for r in logged if MARKER in r.getMessage() or MARKER in str(r.exc_info)]


class TestEchoedFieldNames:
    async def test_a_long_unknown_parameter_name_is_cut(self, client: AsyncClient) -> None:
        resp = await client.get("/v1/jobs", params={"x" * 1000: "1"}, headers=auth_headers())
        [(location, field, code)] = field_codes(resp)
        assert (location, code, len(field)) == ("query", "unknown_field", 200)


class TestUploadSlotsPerTenant:
    async def test_one_tenant_cannot_hold_every_slot(
        self, client: AsyncClient, north: Tenant, test_settings, monkeypatch
    ) -> None:
        from specivo_speech.api.v1.services.creates import TENANT_UPLOADS

        monkeypatch.setattr(test_settings, "max_concurrent_uploads", 4)
        assert test_settings.tenant_upload_slots() == 2
        monkeypatch.setitem(TENANT_UPLOADS.active, north.id, 2)
        resp = await client.post("/v1/files", files={"file": ("t.mp3", CONTENT, "audio/mpeg")}, headers=auth_headers())
        found = error(resp, 503)
        assert (found["code"], resp.headers["retry-after"]) == ("busy", "5")
        assert (await upload(client, headers=_south())).get("id")  # another tenant still uploads

    async def test_the_slot_is_given_back(self, client: AsyncClient, north: Tenant) -> None:
        from specivo_speech.api.v1.services.creates import TENANT_UPLOADS

        await upload(client)
        await client.post("/v1/files", data={"bogus": "1"}, files={"file": ("t.mp3", CONTENT)}, headers=auth_headers())
        assert north.id not in TENANT_UPLOADS.active

    async def test_the_setting_wins_over_the_default(self, test_settings, monkeypatch) -> None:
        monkeypatch.setattr(test_settings, "max_concurrent_uploads", 1)
        assert test_settings.tenant_upload_slots() == 1
        monkeypatch.setattr(test_settings, "max_concurrent_uploads_per_tenant", 3)
        assert test_settings.tenant_upload_slots() == 3


def _server_side(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The records of the service (not of the test's own HTTP client, which logs its URLs)."""
    return [r for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]


def _south() -> dict[str, str]:
    from tests.conftest import other_headers

    return other_headers()

"""Calls of the ``/v1`` API for tests: upload a file, create a job, read the error envelope."""

from __future__ import annotations

from typing import Any

from httpx import AsyncClient, Response

from tests.conftest import auth_headers

CONTENT = b"spoken words"


async def upload(
    client: AsyncClient,
    content: bytes = CONTENT,
    headers: dict[str, str] | None = None,
    part_name: str = "lesson.mp3",
    **form: str,
) -> dict[str, Any]:
    """``POST /v1/files``; returns the file (201 asserted)."""
    resp = await client.post(
        "/v1/files", data=form, files={"file": (part_name, content, "audio/mpeg")}, headers=headers or auth_headers()
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def transcribe(
    client: AsyncClient, file_id: str, headers: dict[str, str] | None = None, **options: Any
) -> Response:
    """``POST /v1/transcriptions`` with JSON; the response as it is."""
    return await client.post(
        "/v1/transcriptions", json={"file_id": file_id, **options}, headers=headers or auth_headers()
    )


async def create_job(client: AsyncClient, headers: dict[str, str] | None = None, **options: Any) -> dict[str, Any]:
    """Upload a file and create a transcription job of it; returns the job (202 asserted)."""
    file = await upload(client, headers=headers)
    resp = await transcribe(client, file["id"], headers=headers, **options)
    assert resp.status_code == 202, resp.text
    return resp.json()


def error(resp: Response, status: int) -> dict[str, Any]:
    """The error object of an envelope answer with ``status``."""
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body) == {"error", "request_id"}
    assert body["request_id"] == resp.headers["x-request-id"]
    return body["error"]


def field_codes(resp: Response) -> list[tuple[str, str, str]]:
    """(location, field, code) of a 422 ``invalid_params``."""
    found = error(resp, 422)
    assert found["code"] == "invalid_params", found
    return [(f["location"], f["field"], f["code"]) for f in found["fields"]]

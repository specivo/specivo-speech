"""``/api/v1/files``: upload, status, retry, transcript, events, delete.

The earlier service's routes over the jobs schema (see ``api/legacy_files.py``): the id
in the path is the transcription job's id. Replaced by the ``/v1`` API.
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated

import aiofiles
from fastapi import APIRouter, Depends, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from specivo_speech.api import legacy_files
from specivo_speech.api.auth import Principal, require_read_batch
from specivo_speech.api.schemas import FileResponse, FileUploadResponse, JobEventResponse
from specivo_speech.api.storage import TooLarge
from specivo_speech.core.settings import Settings, get_settings
from specivo_speech.registry import model_registry as reg

router = APIRouter(prefix="/files", tags=["files"])

Caller = Annotated[Principal, Depends(require_read_batch)]
AppSettings = Annotated[Settings, Depends(get_settings)]


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")


def _validate_model_selection(model: str | None, language: str | None, diarize_method: str | None) -> None:
    if model is None and diarize_method is None:
        return
    try:
        reg.validate_combo(model or reg.DEFAULT_MODEL_ID, language, diarize_method)
    except reg.ComboError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


class UploadFields(BaseModel):
    """The upload's form: the media and its options."""

    file: UploadFile
    queue_name: str | None = Field(default=None, max_length=200)
    language: str | None = None
    quality: str | None = None
    no_diarize: bool | None = None
    model: str | None = None
    diarize_method: str | None = None
    recording_datetime: str | None = None


@router.post("/upload", response_model=FileUploadResponse, status_code=status.HTTP_201_CREATED)
async def upload_file(
    principal: Caller,
    settings: AppSettings,
    fields: Annotated[UploadFields, Form()],
) -> FileUploadResponse:
    """Upload media and queue its transcription. ``queue_name`` is kept as the job's ``client_ref``."""
    file = fields.file
    _validate_model_selection(fields.model, fields.language, fields.diarize_method)
    if file.size is not None and file.size > settings.max_upload_bytes:
        raise _too_large(settings)
    form = legacy_files.UploadForm(
        filename=file.filename or "upload",
        client_ref=fields.queue_name,
        language=fields.language,
        quality=fields.quality,
        no_diarize=fields.no_diarize,
        model=fields.model,
        diarize_method=fields.diarize_method,
        recording_datetime=fields.recording_datetime,
    )
    try:
        return await legacy_files.upload(principal, file, form, settings)
    except TooLarge as exc:
        raise _too_large(settings) from exc


def _too_large(settings: Settings) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        detail=f"File exceeds maximum size of {settings.max_upload_bytes} bytes",
    )


@router.get("/{file_id}", response_model=FileResponse)
async def get_file(file_id: uuid.UUID, principal: Caller) -> FileResponse:
    view = await legacy_files.get(principal.tenant, file_id)
    if view is None:
        raise _not_found()
    return view


@router.post("/{file_id}/retry", response_model=FileResponse)
async def retry_file(file_id: uuid.UUID, principal: Caller) -> FileResponse:
    """Put a failed job back in the queue with fresh attempts (409 unless it failed)."""
    try:
        view = await legacy_files.retry(principal.tenant, file_id)
    except legacy_files.NotFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only a failed file can be retried; this one is {exc.status}",
        ) from exc
    if view is None:
        raise _not_found()
    return view


@router.get("/{file_id}/transcript")
async def get_transcript(
    file_id: uuid.UUID,
    principal: Caller,
    settings: AppSettings,
    format: str = Query(default="json", pattern="^(json|md)$"),
    words: bool = Query(default=True, description="Include word timings (JSON only)"),
) -> Response:
    found, path = await legacy_files.transcript_path(principal.tenant, file_id, settings)
    if not found:
        raise _not_found()
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transcript not yet available")
    try:
        async with aiofiles.open(path, "rb") as f:
            content = await f.read()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transcript file missing") from exc
    name = f"{file_id}"
    if format == "md":
        from specivo_speech.transcript.builder import json_to_markdown

        return Response(
            content=json_to_markdown(json.loads(content)).encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{name}.md"'},
        )
    if not words:
        from specivo_speech.transcript.builder import without_words

        content = json.dumps(without_words(json.loads(content)), ensure_ascii=False).encode("utf-8")
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{name}.json"'},
    )


@router.get("/{file_id}/logs", response_model=list[JobEventResponse])
async def get_file_logs(file_id: uuid.UUID, principal: Caller) -> list[JobEventResponse]:
    """The job's events, newest first."""
    events = await legacy_files.events(principal.tenant, file_id)
    if events is None:
        raise _not_found()
    return events


@router.delete("/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_file(file_id: uuid.UUID, principal: Caller, settings: AppSettings) -> Response:
    if not await legacy_files.delete(principal.tenant, file_id, settings):
        raise _not_found()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

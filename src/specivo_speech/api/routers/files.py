import json
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated

import aiofiles
from fastapi import APIRouter, Depends, Form, HTTPException, Query, UploadFile, status
from fastapi import File as FastAPIFile
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo_speech.api.auth import require_read_batch
from specivo_speech.api.database import get_db
from specivo_speech.api.models import (
    File,
    FileResponse,
    FileStatus,
    FileUploadResponse,
    Log,
    LogLevel,
    LogResponse,
    Queue,
    QueueStatus,
)
from specivo_speech.api.routers.queues import _validate_model_selection
from specivo_speech.api.storage import remove_file_artifacts
from specivo_speech.core.settings import Settings, get_settings

router = APIRouter(
    prefix="/files",
    tags=["files"],
    dependencies=[Depends(require_read_batch)],
)


async def _get_or_create_queue(db: AsyncSession, queue_name: str) -> Queue:
    result = await db.execute(select(Queue).where(Queue.name == queue_name))
    queue = result.scalar_one_or_none()
    if queue is None:
        queue = Queue(id=uuid.uuid4(), name=queue_name)
        db.add(queue)
        await db.flush()
    return queue


def reopen_if_completed(queue: Queue) -> bool:
    """Reopen a completed queue that gets a new file (status active, completed_at null).

    Clients may reuse one queue name for files that arrive over time; "completed" only
    means nothing was left to do. A paused or archived queue keeps its status.
    """
    if queue.status != QueueStatus.completed:
        return False
    queue.status = QueueStatus.active
    queue.completed_at = None
    return True


async def _next_position(db: AsyncSession, queue_id: uuid.UUID) -> int:
    result = await db.execute(select(func.max(File.position)).where(File.queue_id == queue_id))
    max_pos = result.scalar_one_or_none()
    return (max_pos + 1) if max_pos is not None else 0


@router.post("/upload", response_model=FileUploadResponse, status_code=status.HTTP_201_CREATED)
async def upload_file(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    file: UploadFile = FastAPIFile(...),
    queue_name: str = Form(...),
    language: str | None = Form(default=None),
    quality: str | None = Form(default=None),
    no_diarize: bool | None = Form(default=None),
    dual_lang: str | None = Form(default=None),
    model: str | None = Form(default=None),
    diarize_method: str | None = Form(default=None),
    recording_datetime: str | None = Form(default=None),
) -> FileUploadResponse:
    _validate_model_selection(model, language, diarize_method)

    # Validate content length if provided
    content_length = file.size
    if content_length is not None and content_length > settings.max_upload_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds maximum size of {settings.max_upload_bytes} bytes",
        )

    upload_dir = Path(settings.upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)

    original_name = file.filename or "upload"
    ext = Path(original_name).suffix
    file_id = uuid.uuid4()
    stored_filename = f"{file_id}{ext}"
    stored_path = str(upload_dir / stored_filename)

    # Stream file to disk
    total_bytes = 0
    chunk_size = 1024 * 1024  # 1 MB
    try:
        async with aiofiles.open(stored_path, "wb") as out_file:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > settings.max_upload_bytes:
                    await out_file.close()
                    os.unlink(stored_path)
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=f"File exceeds maximum size of {settings.max_upload_bytes} bytes",
                    )
                await out_file.write(chunk)
    except HTTPException:
        raise
    except Exception as exc:
        if os.path.exists(stored_path):
            os.unlink(stored_path)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to store file: {exc}",
        ) from exc

    queue = await _get_or_create_queue(db, queue_name)
    reopened = reopen_if_completed(queue)
    position = await _next_position(db, queue.id)

    # Parse recording_datetime from form field or fallback to filename
    rec_dt = None
    if recording_datetime:
        try:
            rec_dt = datetime.fromisoformat(recording_datetime)
        except (ValueError, TypeError):
            pass
    if rec_dt is None:
        from specivo_speech.transcript.builder import parse_recording_datetime

        rec_dt = parse_recording_datetime(original_name)

    db_file = File(
        id=file_id,
        queue_id=queue.id,
        original_name=original_name,
        stored_path=stored_path,
        file_size_bytes=total_bytes,
        language=language,
        quality=quality,
        no_diarize=no_diarize,
        dual_lang=dual_lang,
        model=model,
        diarize_method=diarize_method,
        position=position,
        recording_datetime=rec_dt,
    )
    db.add(db_file)

    log_entry = Log(
        file_id=file_id,
        queue_id=queue.id,
        event="file_uploaded",
        level=LogLevel.info,
        data={"original_name": original_name, "size_bytes": total_bytes, "position": position},
    )
    db.add(log_entry)
    if reopened:
        db.add(
            Log(
                file_id=file_id,
                queue_id=queue.id,
                event="queue_reopened",
                level=LogLevel.info,
                data={"source": "upload"},
            )
        )
    await db.commit()

    return FileUploadResponse(
        file_id=db_file.id,
        status=db_file.status,
        position=db_file.position,
        queue_id=queue.id,
        queue_name=queue.name,
        queue_status=queue.status,
        original_name=original_name,
        file_size_bytes=total_bytes,
    )


@router.get("/{file_id}", response_model=FileResponse)
async def get_file(
    file_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> FileResponse:
    result = await db.execute(select(File).where(File.id == file_id))
    db_file = result.scalar_one_or_none()
    if db_file is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    # Resolve effective settings: file overrides queue overrides defaults
    queue_result = await db.execute(select(Queue).where(Queue.id == db_file.queue_id))
    queue = queue_result.scalar_one_or_none()

    response = FileResponse.model_validate(db_file)

    # Annotate with resolved settings (what the daemon will actually use)
    if queue:
        if response.language is None:
            response.language = queue.language
        if response.quality is None:
            response.quality = queue.quality
        if response.no_diarize is None:
            response.no_diarize = queue.no_diarize
        if response.dual_lang is None:
            response.dual_lang = queue.dual_lang
        if response.model is None:
            response.model = queue.model
        if response.diarize_method is None:
            response.diarize_method = queue.diarize_method

    return response


@router.post("/{file_id}/retry", response_model=FileResponse)
async def retry_file(
    file_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> FileResponse:
    """Put a failed file back in its queue for a new run.

    Only a ``failed`` file can be retried (409 otherwise). The retry counter starts
    again from zero, so the file gets the usual automatic retries; the previous count
    and error are kept in the ``file_retry`` log event. A completed queue is reopened
    (``active``) so the daemon picks the file up; a paused queue stays paused.
    """
    result = await db.execute(select(File).where(File.id == file_id).with_for_update())
    db_file = result.scalar_one_or_none()
    if db_file is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    if db_file.status != FileStatus.failed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only a failed file can be retried; this one is {db_file.status.value}",
        )

    previous = {"retry_count": db_file.retry_count, "error": db_file.error_message}
    db_file.status = FileStatus.pending
    db_file.error_message = None
    db_file.retry_count = 0
    db_file.next_attempt_at = None
    db_file.claimed_by = None
    db_file.heartbeat_at = None
    db_file.started_at = None
    db_file.completed_at = None

    queue = (await db.execute(select(Queue).where(Queue.id == db_file.queue_id))).scalar_one()
    reopened = queue.status == QueueStatus.completed
    if reopened:
        queue.status = QueueStatus.active
        queue.completed_at = None

    db.add(
        Log(
            file_id=db_file.id,
            queue_id=queue.id,
            event="file_retry",
            level=LogLevel.info,
            data={
                "source": "api",
                "queue_reopened": reopened,
                "previous_retry_count": previous["retry_count"],
                "previous_error": (previous["error"] or "")[:2000] or None,
            },
        )
    )
    await db.commit()
    await db.refresh(db_file)
    return FileResponse.model_validate(db_file)


@router.get("/{file_id}/transcript")
async def get_transcript(
    file_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    format: str = Query(default="json", pattern="^(json|md)$"),
    v: int | None = Query(default=None, ge=1, le=2, description="Transcript format version; default: as stored"),
    words: bool = Query(default=True, description="Include word timings (JSON only)"),
) -> Response:
    result = await db.execute(select(File).where(File.id == file_id))
    db_file = result.scalar_one_or_none()
    if db_file is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    if not db_file.transcript_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transcript not yet available",
        )

    transcript_path = Path(db_file.transcript_path)
    if not transcript_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transcript file missing from disk",
        )

    async with aiofiles.open(transcript_path, "rb") as f:
        content = await f.read()

    if format == "md":
        # If the file is JSON, convert to markdown
        if transcript_path.suffix == ".json":
            from specivo_speech.transcript.builder import json_to_markdown

            transcript_data = json.loads(content)
            md_content = json_to_markdown(transcript_data)
            md_filename = transcript_path.stem + ".md"
            return Response(
                content=md_content.encode("utf-8"),
                media_type="text/markdown; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{md_filename}"',
                },
            )
        # Already markdown (legacy files)
        return Response(
            content=content,
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{transcript_path.name}"',
            },
        )

    # Default: serve as JSON
    if transcript_path.suffix == ".json":
        if v is not None or not words:
            from specivo_speech.transcript.builder import to_v1, without_words

            data = json.loads(content)
            if v == 1:
                data = to_v1(data)
            if not words:
                data = without_words(data)
            content = json.dumps(data, ensure_ascii=False).encode("utf-8")
        return Response(
            content=content,
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{transcript_path.name}"',
            },
        )
    # Legacy .md file requested as JSON — return as-is with markdown type
    return Response(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{transcript_path.name}"',
        },
    )


@router.get("/{file_id}/logs", response_model=list[LogResponse])
async def get_file_logs(
    file_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[LogResponse]:
    result = await db.execute(select(File.id).where(File.id == file_id))
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    logs_result = await db.execute(select(Log).where(Log.file_id == file_id).order_by(Log.created_at.desc()).limit(500))
    return [LogResponse.model_validate(log) for log in logs_result.scalars()]


@router.delete("/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_file(
    file_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    result = await db.execute(select(File).where(File.id == file_id))
    db_file = result.scalar_one_or_none()
    if db_file is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    stored_path = db_file.stored_path
    transcript_path = db_file.transcript_path

    await db.delete(db_file)
    await db.commit()

    # Clean up disk files after DB commit succeeds
    remove_file_artifacts(file_id, stored_path, transcript_path, settings.samples_dir)

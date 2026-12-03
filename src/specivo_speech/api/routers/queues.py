import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from specivo_speech.api.auth import require_read_batch
from specivo_speech.api.database import get_db
from specivo_speech.api.models import (
    File,
    FileStatusCount,
    PostAction,
    Queue,
    QueueCreate,
    QueueListItem,
    QueueListResponse,
    QueueResponse,
    QueueUpdate,
    QueueWithFilesResponse,
)
from specivo_speech.api.storage import remove_file_artifacts
from specivo_speech.core.settings import Settings, get_settings
from specivo_speech.registry import model_registry as reg

router = APIRouter(
    prefix="/queues",
    tags=["queues"],
    dependencies=[Depends(require_read_batch)],
)


def _validate_model_selection(model, language, diarize_method) -> None:
    if model is None and diarize_method is None:
        return
    if model is None:
        # diarize_method set without model: validate against the default model
        model = reg.DEFAULT_MODEL_ID
    try:
        reg.validate_combo(model, language, diarize_method)
    except reg.ComboError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


_SHUTDOWN_ACTIONS = {PostAction.shutdown, PostAction.shutdown_delete}


def _validate_post_action(post_action: PostAction | None, settings: Settings) -> None:
    """Refuse a host-shutdown post-action where machine control is off."""
    if post_action in _SHUTDOWN_ACTIONS and not settings.machine_control_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"post_action '{post_action.value}' is not allowed: machine control is disabled on this deployment",
        )


def _build_file_counts(files: list[File]) -> FileStatusCount:
    counts = FileStatusCount()
    for f in files:
        setattr(counts, f.status.value, getattr(counts, f.status.value) + 1)
    return counts


async def _get_file_counts_for_queues(db: AsyncSession, queue_ids: list[uuid.UUID]) -> dict[uuid.UUID, FileStatusCount]:
    if not queue_ids:
        return {}
    result = await db.execute(
        select(File.queue_id, File.status, func.count(File.id))
        .where(File.queue_id.in_(queue_ids))
        .group_by(File.queue_id, File.status)
    )
    counts: dict[uuid.UUID, FileStatusCount] = {}
    for queue_id, file_status, count in result:
        if queue_id not in counts:
            counts[queue_id] = FileStatusCount()
        setattr(counts[queue_id], file_status.value, count)
    return counts


@router.get("", response_model=QueueListResponse)
async def list_queues(db: Annotated[AsyncSession, Depends(get_db)]) -> QueueListResponse:
    result = await db.execute(select(Queue).order_by(Queue.priority.asc(), Queue.created_at.asc()))
    queues = result.scalars().all()

    queue_ids = [q.id for q in queues]
    file_counts = await _get_file_counts_for_queues(db, queue_ids)

    items = [
        QueueListItem(
            **QueueResponse.model_validate(q).model_dump(),
            file_counts=file_counts.get(q.id, FileStatusCount()),
        )
        for q in queues
    ]
    return QueueListResponse(queues=items, total=len(items))


@router.post("", response_model=QueueResponse, status_code=status.HTTP_201_CREATED)
async def create_queue(
    payload: QueueCreate,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> QueueResponse:
    _validate_post_action(payload.post_action, settings)
    existing = await db.execute(select(Queue).where(Queue.name == payload.name))
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Queue '{payload.name}' already exists",
        )

    _validate_model_selection(payload.model, payload.language, payload.diarize_method)

    queue = Queue(
        id=uuid.uuid4(),
        name=payload.name,
        priority=payload.priority,
        language=payload.language,
        quality=payload.quality,
        no_diarize=payload.no_diarize,
        dual_lang=payload.dual_lang,
        post_action=payload.post_action,
        model=payload.model,
        diarize_method=payload.diarize_method,
    )
    db.add(queue)
    await db.commit()
    await db.refresh(queue)
    return QueueResponse.model_validate(queue)


@router.get("/{queue_id}", response_model=QueueWithFilesResponse)
async def get_queue(
    queue_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> QueueWithFilesResponse:
    result = await db.execute(select(Queue).where(Queue.id == queue_id).options(selectinload(Queue.files)))
    queue = result.scalar_one_or_none()
    if queue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Queue not found")

    files_ordered = sorted(queue.files, key=lambda f: f.position)
    from specivo_speech.api.models import FileResponse

    return QueueWithFilesResponse(
        **QueueResponse.model_validate(queue).model_dump(),
        files=[FileResponse.model_validate(f) for f in files_ordered],
        file_counts=_build_file_counts(queue.files),
    )


@router.patch("/{queue_id}", response_model=QueueResponse)
async def update_queue(
    queue_id: uuid.UUID,
    payload: QueueUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> QueueResponse:
    _validate_post_action(payload.post_action, settings)
    result = await db.execute(select(Queue).where(Queue.id == queue_id))
    queue = result.scalar_one_or_none()
    if queue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Queue not found")

    update_data = payload.model_dump(exclude_unset=True)
    if not update_data:
        return QueueResponse.model_validate(queue)

    if "model" in update_data or "diarize_method" in update_data or "language" in update_data:
        _validate_model_selection(
            update_data.get("model", queue.model),
            update_data.get("language", queue.language),
            update_data.get("diarize_method", queue.diarize_method),
        )

    # Validate chain_after_id references an existing queue
    if "chain_after_id" in update_data and update_data["chain_after_id"] is not None:
        chain_result = await db.execute(select(Queue.id).where(Queue.id == update_data["chain_after_id"]))
        if chain_result.scalar_one_or_none() is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="chain_after_id queue not found",
            )

    for field, value in update_data.items():
        setattr(queue, field, value)

    await db.commit()
    await db.refresh(queue)
    return QueueResponse.model_validate(queue)


@router.delete("/{queue_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_queue(
    queue_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    """Delete the queue; the database cascades to its files, segments and samples.

    The files' uploads, transcripts and speaker samples are then removed from disk,
    as DELETE /files/{id} does for one file.
    """
    result = await db.execute(select(Queue).where(Queue.id == queue_id))
    queue = result.scalar_one_or_none()
    if queue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Queue not found")

    artifacts = (
        await db.execute(select(File.id, File.stored_path, File.transcript_path).where(File.queue_id == queue_id))
    ).all()

    await db.delete(queue)
    await db.commit()

    for file_id, stored_path, transcript_path in artifacts:
        remove_file_artifacts(file_id, stored_path, transcript_path, settings.samples_dir)


@router.post("/{queue_id}/reorder", status_code=status.HTTP_204_NO_CONTENT)
async def reorder_queue_files(
    queue_id: uuid.UUID,
    file_ids: list[uuid.UUID],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> None:
    result = await db.execute(select(Queue.id).where(Queue.id == queue_id))
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Queue not found")

    # Verify all file IDs belong to this queue
    files_result = await db.execute(select(File.id).where(File.queue_id == queue_id))
    existing_ids = {row for row in files_result.scalars()}
    for fid in file_ids:
        if fid not in existing_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"File {fid} does not belong to queue {queue_id}",
            )

    for position, file_id in enumerate(file_ids):
        await db.execute(update(File).where(File.id == file_id).values(position=position))
    await db.commit()


class ChainRequest(BaseModel):
    chain_after_id: uuid.UUID | None = None


@router.post("/{queue_id}/chain", response_model=QueueResponse)
async def set_queue_chain(
    queue_id: uuid.UUID,
    payload: ChainRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> QueueResponse:
    result = await db.execute(select(Queue).where(Queue.id == queue_id))
    queue = result.scalar_one_or_none()
    if queue is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Queue not found")

    if payload.chain_after_id is not None:
        chain_result = await db.execute(select(Queue.id).where(Queue.id == payload.chain_after_id))
        if chain_result.scalar_one_or_none() is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="chain_after_id queue not found",
            )

    queue.chain_after_id = payload.chain_after_id
    await db.commit()
    await db.refresh(queue)
    return QueueResponse.model_validate(queue)

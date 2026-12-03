import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo_speech.api.auth import require_read_batch
from specivo_speech.api.database import get_db
from specivo_speech.api.models import Log, LogLevel, LogResponse

router = APIRouter(
    prefix="/logs",
    tags=["logs"],
    dependencies=[Depends(require_read_batch)],
)


@router.get("", response_model=list[LogResponse])
async def list_logs(
    db: Annotated[AsyncSession, Depends(get_db)],
    level: Annotated[LogLevel | None, Query()] = None,
    event: Annotated[str | None, Query()] = None,
    file_id: Annotated[uuid.UUID | None, Query()] = None,
    queue_id: Annotated[uuid.UUID | None, Query()] = None,
    since: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> list[LogResponse]:
    query = select(Log)

    if level is not None:
        query = query.where(Log.level == level)
    if event is not None:
        query = query.where(Log.event == event)
    if file_id is not None:
        query = query.where(Log.file_id == file_id)
    if queue_id is not None:
        query = query.where(Log.queue_id == queue_id)
    if since is not None:
        query = query.where(Log.created_at >= since)

    query = query.order_by(Log.created_at.desc()).limit(limit)

    result = await db.execute(query)
    return [LogResponse.model_validate(log) for log in result.scalars()]

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo_speech.api.auth import require_read_batch
from specivo_speech.api.database import get_db
from specivo_speech.api.models import (
    File,
    Segment,
    SegmentResponse,
    SegmentUpdate,
)

router = APIRouter(
    tags=["segments"],
    dependencies=[Depends(require_read_batch)],
)


@router.get("/files/{file_id}/segments", response_model=list[SegmentResponse])
async def list_segments(
    file_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    speaker: str | None = Query(default=None),
    reviewed: bool | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=5000),
    offset: int = Query(default=0, ge=0),
    words: bool = Query(default=False, description="Include per-word timings"),
) -> list[SegmentResponse]:
    result = await db.execute(select(File.id).where(File.id == file_id))
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")

    stmt = select(Segment).where(Segment.file_id == file_id)
    if speaker is not None:
        stmt = stmt.where(Segment.speaker == speaker)
    if reviewed is not None:
        stmt = stmt.where(Segment.reviewed == reviewed)
    stmt = stmt.order_by(Segment.position).offset(offset).limit(limit)

    rows = await db.execute(stmt)
    out = [SegmentResponse.model_validate(s) for s in rows.scalars()]
    if not words:
        for seg in out:
            seg.words = None
    return out


@router.patch("/segments/{segment_id}", response_model=SegmentResponse)
async def update_segment(
    segment_id: uuid.UUID,
    body: SegmentUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SegmentResponse:
    result = await db.execute(select(Segment).where(Segment.id == segment_id))
    segment = result.scalar_one_or_none()
    if segment is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Segment not found")

    update_data = body.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(segment, field, value)

    if "reviewed" in update_data and update_data["reviewed"]:
        segment.reviewed_at = datetime.now(UTC)

    await db.commit()
    await db.refresh(segment)
    return SegmentResponse.model_validate(segment)

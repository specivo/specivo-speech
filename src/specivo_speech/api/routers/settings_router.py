from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo_speech.api.auth import require_admin
from specivo_speech.api.database import get_db
from specivo_speech.api.models import Setting, SettingResponse, SettingUpdate

router = APIRouter(
    prefix="/settings",
    tags=["settings"],
    dependencies=[Depends(require_admin)],
)

READ_ONLY_KEYS = {"daemon_status", "models_loaded", "current_file_id"}


@router.get("", response_model=list[SettingResponse])
async def list_settings(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[SettingResponse]:
    result = await db.execute(select(Setting).order_by(Setting.key))
    return [SettingResponse.model_validate(s) for s in result.scalars()]


@router.put("/{key}", response_model=SettingResponse)
async def update_setting(
    key: str,
    body: SettingUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> SettingResponse:
    if key in READ_ONLY_KEYS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Setting '{key}' is read-only",
        )

    result = await db.execute(select(Setting).where(Setting.key == key))
    setting = result.scalar_one_or_none()
    if setting is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Setting '{key}' not found",
        )

    setting.value = body.value
    await db.commit()
    await db.refresh(setting)
    return SettingResponse.model_validate(setting)

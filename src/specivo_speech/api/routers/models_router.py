"""List available transcription models and their valid combinations."""

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo_speech.api.auth import require_read
from specivo_speech.api.database import get_db
from specivo_speech.api.models import ModelInfo, ModelsListResponse, Setting
from specivo_speech.registry import model_registry as reg

router = APIRouter(
    prefix="/models",
    tags=["models"],
    dependencies=[Depends(require_read)],
)


async def _get_setting(db: AsyncSession, key: str, default: str) -> str:
    row = (await db.execute(select(Setting).where(Setting.key == key))).scalar_one_or_none()
    return row.value if row and row.value is not None else default


@router.get("", response_model=ModelsListResponse)
async def list_models(db: AsyncSession = Depends(get_db)) -> ModelsListResponse:
    enabled_raw = await _get_setting(db, "enabled_models", "")
    default_model = await _get_setting(db, "default_model", reg.DEFAULT_MODEL_ID)
    enabled_ids = [x.strip() for x in enabled_raw.split(",") if x.strip()] or None

    models = [
        ModelInfo(
            id=s.id,
            label=s.label,
            engine=s.engine,
            languages=list(s.languages),
            default_language=s.default_language,
            diarization_methods=list(s.diarization),
            available=reg.is_available(s),
            capabilities=s.capabilities(),
        )
        for s in reg.enabled_models(enabled_ids)
    ]
    return ModelsListResponse(
        models=models,
        diarization_methods=list(reg.DIARIZATION_METHODS),
        default_model=default_model,
    )

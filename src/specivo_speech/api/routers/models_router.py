"""List available transcription models and their valid combinations."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from specivo_speech.api.auth import Principal, require_read
from specivo_speech.api.schemas import ModelInfo, ModelsListResponse
from specivo_speech.core.settings import Settings, get_settings
from specivo_speech.registry import model_registry as reg

router = APIRouter(prefix="/models", tags=["models"])


@router.get("", response_model=ModelsListResponse)
async def list_models(
    _: Annotated[Principal, Depends(require_read)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ModelsListResponse:
    """The models of ENABLED_MODELS (every model when unset); the default is DEFAULT_MODEL."""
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
        for s in reg.enabled_models(settings.enabled_model_ids())
    ]
    return ModelsListResponse(
        models=models,
        diarization_methods=list(reg.DIARIZATION_METHODS),
        default_model=settings.default_model or reg.DEFAULT_MODEL_ID,
    )

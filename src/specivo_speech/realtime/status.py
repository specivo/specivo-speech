"""``GET /v1/recognize/status``: the answering worker's pinned models, gates and slots.

Numbers of this process only, shared by every tenant (so the ``operator`` scope): no tenant,
key, request or content appears in them.
"""

from __future__ import annotations

from specivo_speech.api.v1.schemas.recognize import PinnedModelStatus, RecognizeStatus, SlotUsage
from specivo_speech.core.settings import RealtimeSettings
from specivo_speech.realtime.flow import Slots
from specivo_speech.realtime.pinned import PinnedModels


def snapshot(models: PinnedModels | None, cfg: RealtimeSettings, decodes: Slots, bodies: Slots) -> RecognizeStatus:
    """The status now; ``models`` is None only before the worker has built its models."""
    pinned = [] if models is None else [_model(model_id, models) for model_id in models.ids]
    return RecognizeStatus(
        ready=models is not None and models.ready,
        shared_gate=models.shared_gate if models is not None else cfg.shared_gate,
        max_waiting=_max_waiting(models, cfg),
        models=pinned,
        decode_slots=SlotUsage(in_use=decodes.in_use, limit=decodes.limit),
        body_slots=SlotUsage(in_use=bodies.in_use, limit=bodies.limit),
    )


def _max_waiting(models: PinnedModels | None, cfg: RealtimeSettings) -> int:
    """The waiting room of the gates in use (the setting before the models are built)."""
    if models is None:
        return cfg.max_waiting
    return next(iter(models.services.values())).gate.max_waiting


def _model(model_id: str, models: PinnedModels) -> PinnedModelStatus:
    service = models.services[model_id]
    return PinnedModelStatus(
        id=model_id,
        ready=service.ready,
        waiting=service.waiting,
        busy=service.busy,
        idle_secs=round(service.idle_secs, 3),
        load_error=service.load_error or (None if service.ready else models.prepare_error),
    )

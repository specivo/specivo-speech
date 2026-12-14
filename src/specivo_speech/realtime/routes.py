"""``POST /v1/recognize`` and its status on an app: the realtime worker's (``realtime.main``) and
the one app of the local profile (``local.app``).

What they read is on ``app.state``: the models (``models``: None while there are none), the
settings, the decode and body slots, and the usage rows of abandoned calls, which the app
closes (``abandoned_rows.close()``) before its database engine goes.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import BackgroundTasks, FastAPI, Query, Request

from specivo_speech.api.v1.routers import recognize as contract
from specivo_speech.api.v1.schemas.recognize import RecognizeQuery, RecognizeStatus
from specivo_speech.core import metrics
from specivo_speech.core.settings import RealtimeSettings
from specivo_speech.realtime import flow, http, status, usage
from specivo_speech.realtime.pinned import PinnedModels


def prepare(app: FastAPI, settings: RealtimeSettings) -> None:
    """The state of the routes, but the models."""
    app.state.settings = settings
    app.state.decode_slots = flow.Slots(flow.MAX_PARALLEL_DECODES)
    app.state.body_slots = flow.Slots(flow.MAX_PARALLEL_BODIES)
    app.state.abandoned_rows = usage.AbandonedRows()


def add(app: FastAPI) -> None:
    app.add_api_route(http.RECOGNIZE_PATH, recognize, methods=["POST"], **contract.route_kwargs())
    app.add_api_route(http.STATUS_PATH, recognize_status, methods=["GET"], **contract.status_route_kwargs())


def prime_metrics(models: PinnedModels) -> None:
    """The recognize calls and the recognized audio of each model, at 0 (``core.metrics.prime``)."""
    flow.prime_metrics(models.ids)
    metrics.prime_audio(usage.KIND, models.ids)


async def recognize_status(request: Request) -> RecognizeStatus:
    """The worker's pinned models, gates and slots (``realtime.status``); the `operator` scope."""
    state = request.app.state
    return status.snapshot(state.models, state.settings, state.decode_slots, state.body_slots)


async def recognize(
    request: Request, query: Annotated[RecognizeQuery, Query()], background: BackgroundTasks
) -> dict[str, Any]:
    params = flow.Params(query.model, query.language, query.words, query.text)
    answer = await flow.run(request, params)
    background.add_task(usage.record, answer.usage)
    return answer.body

"""The one HTTP app of the local profile: the API's routes and ``POST /v1/recognize``.

Recognize uses the model pool of the batch worker in this process (``realtime.pinned.
build_shared``). Each route answers as it does on a server, where recognize is a process of
its own.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI

from specivo_speech.api import main as api
from specivo_speech.api.blobs import close_blob_io
from specivo_speech.core.settings import RealtimeSettings
from specivo_speech.realtime import http, routes
from specivo_speech.realtime.pinned import PinnedModels
from specivo_speech.store import engine

log = logging.getLogger("local")


def build_app(models: PinnedModels | None, settings: RealtimeSettings) -> FastAPI:
    """``models``: what recognize offers; None (no installed model can) answers 503."""
    app = api.build_app(_lifespan(models))
    routes.prepare(app, settings)
    app.state.models = models
    app.add_middleware(http.RecognizeLog)
    routes.add(app)
    return app


def _lifespan(models: PinnedModels | None) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        api.prime_metrics(app)
        if models is not None:
            routes.prime_metrics(models)
        # models named in REALTIME_MODELS: recognize answers 503 until they are warm
        warming = asyncio.create_task(asyncio.to_thread(_warm_up, models))
        yield
        await app.state.abandoned_rows.close()  # before the engine goes: no row starts a new one
        warming.cancel()
        close_blob_io()
        await engine.dispose_async()

    return lifespan


def _warm_up(models: PinnedModels | None) -> None:
    if models is None:
        log.info("No installed model can recognize: POST /v1/recognize answers 503")
    elif models.ready:
        log.info("Recognize models, loaded with their first call: %s", ", ".join(models.ids))
    else:
        models.load_and_warm_up()

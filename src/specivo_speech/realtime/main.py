"""Realtime recognize worker: ``POST /v1/recognize`` with several pinned, warm models.

A separate process from the API and the batch daemon (run with ``specivo-speech realtime``),
so a short request never waits behind a batch file or a model swap.

Stateless by design: the request body is read into memory with a size cap, decoded
through ffmpeg pipes, recognised, and dropped. No audio and no text is written to disk,
to the database or to the logs. The database holds the keys it checks and the usage
record of each answered call (``realtime.usage``).

Routes:

- ``POST /v1/recognize`` (added in 0.2.0): the ``/v1`` contract (``api.v1.routers.recognize``),
  key check and error body as every ``/v1`` route (``api.v1.security.require``).
- ``GET /v1/recognize/status`` (added in 0.3.0): the pinned models, gates and slots of this
  worker, to a key with the ``operator`` scope (``realtime.status``).
- ``GET /healthz`` (the process answers) and ``GET /readyz`` (every pinned model warm and
  the database answering), no key.
- ``GET /metrics`` (added in 0.3.0): the process's metrics, to a key with the ``operator``
  scope (also on ``METRICS_PORT`` without a key, ``core.probe_server``).

The 0.1.0 routes under ``/api/v1/recognize`` (deprecated in 0.2.0) were removed in 0.3.0.

The response object is shaped so that a later streaming mode can send the same object as
its ``partial`` and ``final`` messages.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import BackgroundTasks, FastAPI, Query, Request
from fastapi.responses import Response

from specivo_speech.api.v1 import http as v1_http
from specivo_speech.api.v1 import observe, security
from specivo_speech.api.v1.errors import ErrorCode, retry_later
from specivo_speech.api.v1.readiness import ReadyCache
from specivo_speech.api.v1.routers import recognize as contract
from specivo_speech.api.v1.routers._contract import route
from specivo_speech.api.v1.routers.service import METRICS_ROUTE, get_metrics
from specivo_speech.api.v1.schemas.health import Liveness, Readiness
from specivo_speech.api.v1.schemas.recognize import RecognizeQuery, RecognizeStatus
from specivo_speech.core import metrics, observability
from specivo_speech.core.settings import RealtimeSettings, get_realtime_settings, get_settings
from specivo_speech.realtime import flow, http, status, usage
from specivo_speech.realtime.pinned import PinnedModels, build
from specivo_speech.realtime.service import RecognizeService
from specivo_speech.store import engine as store_engine

log = logging.getLogger("realtime")

_PROBE_TIMEOUT_SECS = 5.0

# A readiness probe waits this long for the check on the event loop (then: not ready).
READY_TIMEOUT_SECS = 3.0


async def _database_answers() -> bool:
    try:
        await asyncio.wait_for(store_engine.ping(), _PROBE_TIMEOUT_SECS)
    except Exception as exc:
        log.warning("Not ready: %s", type(exc).__name__)
        return False
    return True


# /readyz takes no key: at most one database round trip per period.
DATABASE_READY = ReadyCache(_database_answers)


def create_app(
    service: RecognizeService | None = None,
    settings: RealtimeSettings | None = None,
    models: PinnedModels | None = None,
) -> FastAPI:
    """Build the app. Tests pass ready models (or one service) with fake recognisers;
    without them the lifespan loads the pinned models of ``settings``."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_engine = await _start(app)
        prime_metrics(app)
        interval = app.state.settings.keepwarm_secs
        # waits for the models to be ready, then keeps their memory in use
        keepwarm = app.state.models.keep_warm(interval, app.state.decode_slots) if interval > 0 else None
        yield
        if keepwarm is not None:
            keepwarm.cancel()
            try:
                await keepwarm
            except asyncio.CancelledError:
                pass
        await app.state.abandoned_rows.close()  # before the engine goes: no row starts a new one
        if owns_engine:
            app.state.observed.stop()
            await store_engine.dispose_async()

    app = v1_http.SpeechAPI(
        title="Specivo Speech realtime recognize",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.models = models if models is not None else (PinnedModels.of(service) if service else None)
    app.state.settings = settings or get_realtime_settings()
    app.state.decode_slots = flow.Slots(flow.MAX_PARALLEL_DECODES)
    app.state.body_slots = flow.Slots(flow.MAX_PARALLEL_BODIES)
    app.state.abandoned_rows = usage.AbandonedRows()
    http.install(app)

    app.add_api_route("/healthz", healthz, methods=["GET"], response_model=Liveness, **route(scope=None))
    app.add_api_route("/readyz", readyz, methods=["GET"], response_model=Readiness, **route(scope=None))
    app.add_api_route(
        "/metrics", get_metrics, methods=["GET"], response_class=Response, include_in_schema=False, **METRICS_ROUTE
    )
    app.add_api_route(http.RECOGNIZE_PATH, recognize, methods=["POST"], **contract.route_kwargs())
    app.add_api_route(http.STATUS_PATH, recognize_status, methods=["GET"], **contract.status_route_kwargs())
    return app


async def _start(app: FastAPI) -> bool:
    """Without models given: the schema, the database engine, and the pinned models
    loading in the background (``/readyz`` answers 503 until they are warm). Returns
    whether this app configured the engine (and disposes of it)."""
    if app.state.models is not None:
        return False
    models = build(app.state.settings)  # a bad REALTIME_MODELS stops the start before any database work
    api_settings = get_settings()
    api_settings.require_database_password()
    from specivo_speech.store.migrate import prepare_schema

    await asyncio.to_thread(prepare_schema, api_settings.migrate_on_start)
    # Key lookups and usage records only: a small pool (the API's default is sized for
    # uploads), and a short wait for a connection, well inside a request's deadline
    # (REALTIME_DB_POOL_*, core.settings_database).
    pool = app.state.settings.realtime_pool_options()
    store_engine.configure(async_=store_engine.make_async_engine(**pool))
    app.state.models = models
    app.state.observed = observability.start("realtime", app.state.settings, _ready_from_thread(app))
    app.state.loader = asyncio.create_task(asyncio.to_thread(app.state.models.load_and_warm_up))
    return True


def prime_metrics(app: FastAPI) -> None:
    """The series this worker exports, at 0 before its first request (``core.metrics.prime``):
    its routes, rate limits, recognize calls, model loads and recognized audio per pinned
    model, and the media tools that decode the audio."""
    from specivo_speech.media import runner as media_runner

    models: PinnedModels = app.state.models
    observe.prime(app)
    security.prime_metrics(webhook_sends=False)
    flow.prime_metrics(models.ids)
    metrics.prime(metrics.MODEL_LOAD_SECONDS, [(model_id, models.device) for model_id in models.ids])
    metrics.prime_audio(usage.KIND, models.ids)
    media_runner.prime_metrics()


def _ready_from_thread(app: FastAPI) -> Callable[[], bool]:
    """``/readyz`` of the probe server (``METRICS_PORT``, its own thread): every pinned
    model warm and the database answering, as on the main port."""
    loop = asyncio.get_running_loop()

    def ready() -> bool:
        models: PinnedModels | None = app.state.models
        if models is None or not models.ready:
            return False
        future = asyncio.run_coroutine_threadsafe(DATABASE_READY.ready(), loop)
        try:
            return future.result(timeout=READY_TIMEOUT_SECS)
        except TimeoutError:
            future.cancel()
            return False

    return ready


# -- probes -------------------------------------------------------------------------


async def healthz() -> Liveness:
    """The process answers. No key, no details."""
    return Liveness()


async def readyz(request: Request) -> Readiness:
    """Every pinned model is loaded and warmed up, and the database (keys, usage) answers.
    No key; otherwise 503 `not_ready` without saying which check failed."""
    models: PinnedModels | None = request.app.state.models
    if models is None or not models.ready or not await DATABASE_READY.ready():
        raise retry_later(503, ErrorCode.NOT_READY, "The service is not ready.")
    return Readiness()


# -- /v1/recognize ------------------------------------------------------------------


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


app = create_app()

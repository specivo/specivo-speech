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
- ``GET /healthz`` (the process answers) and ``GET /readyz`` (every pinned model warm and
  the database answering), no key.
- ``GET /metrics`` (added in 0.3.0): the process's metrics, to a key with the ``operator``
  scope (also on ``METRICS_PORT`` without a key, ``core.probe_server``).
- ``POST /api/v1/recognize``, ``GET /api/v1/recognize/health``, ``GET /api/v1/recognize/status``:
  the 0.1.0 routes, deprecated in 0.2.0, with their 0.1.0 answers (``realtime.http``).

The response object is shaped so that a later streaming mode can send the same object as
its ``partial`` and ``final`` messages.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import BackgroundTasks, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response

from specivo_speech.api.v1 import http as v1_http
from specivo_speech.api.v1.errors import ErrorCode, FieldCode, FieldError, invalid_params, retry_later
from specivo_speech.api.v1.readiness import ReadyCache
from specivo_speech.api.v1.routers import recognize as contract
from specivo_speech.api.v1.routers._contract import route
from specivo_speech.api.v1.routers.service import METRICS_ROUTE, get_metrics
from specivo_speech.api.v1.schemas.health import Liveness, Readiness
from specivo_speech.api.v1.schemas.recognize import RecognizeQuery
from specivo_speech.api.v1.security import require_recognize
from specivo_speech.core import observability
from specivo_speech.core.settings import RealtimeSettings, get_realtime_settings, get_settings
from specivo_speech.realtime import flow, http, usage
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
    app.state.decode_slots = asyncio.Semaphore(flow.MAX_PARALLEL_DECODES)
    app.state.body_slots = asyncio.Semaphore(flow.MAX_PARALLEL_BODIES)
    app.state.abandoned_rows = usage.AbandonedRows()
    http.install(app)

    app.add_api_route("/healthz", healthz, methods=["GET"], response_model=Liveness, **route(scope=None))
    app.add_api_route("/readyz", readyz, methods=["GET"], response_model=Readiness, **route(scope=None))
    app.add_api_route(
        "/metrics", get_metrics, methods=["GET"], response_class=Response, include_in_schema=False, **METRICS_ROUTE
    )
    app.add_api_route(http.RECOGNIZE_PATH, recognize, methods=["POST"], **contract.route_kwargs())

    # Deprecated in 0.2.0: the 0.1.0 routes, with their 0.1.0 answers.
    app.add_api_route(http.LEGACY_PATH, legacy_recognize, methods=["POST"], dependencies=[Depends(require_recognize)])
    app.add_api_route(http.LEGACY_HEALTH_PATH, legacy_health, methods=["GET"])
    app.add_api_route(
        http.LEGACY_STATUS_PATH, legacy_status, methods=["GET"], dependencies=[Depends(require_recognize)]
    )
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
    # uploads), and a short wait for a connection, well inside a request's deadline.
    store_engine.configure(async_=store_engine.make_async_engine(pool_size=2, max_overflow=4, pool_timeout=3))
    app.state.models = models
    app.state.observed = observability.start("realtime", app.state.settings, _ready_from_thread(app))
    app.state.loader = asyncio.create_task(asyncio.to_thread(app.state.models.load_and_warm_up))
    return True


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


async def recognize(
    request: Request, query: Annotated[RecognizeQuery, Query()], background: BackgroundTasks
) -> dict[str, Any]:
    params = flow.Params(query.model, query.language, query.words, query.text)
    answer = await flow.run(request, params)
    background.add_task(usage.record, answer.usage)
    return answer.body


# -- deprecated in 0.2.0: the 0.1.0 routes ------------------------------------------

_TRUE = ("true", "1", "yes", "on", "t", "y")
_FALSE = ("false", "0", "no", "off", "f", "n")


def _legacy_params(request: Request) -> flow.Params:
    """The 0.1.0 query: unknown parameters are ignored, as they were then."""
    q = request.query_params
    words = q.get("words", "false").lower()
    text = q.get("text", "both")
    checks = {"words": words in _TRUE + _FALSE, "text": text in ("both", "punctuated", "raw")}
    bad = [name for name, ok in checks.items() if not ok]
    if bad:
        raise invalid_params(
            FieldError(location="query", field=name, code=FieldCode.INVALID_VALUE, message="Invalid value.")
            for name in bad
        )
    return flow.Params(q.get("model") or None, q.get("language") or None, words in _TRUE, text)


async def legacy_recognize(request: Request, background: BackgroundTasks) -> JSONResponse:
    """``POST /api/v1/recognize`` (deprecated in 0.2.0; use ``POST /v1/recognize``)."""
    answer = await flow.run(request, _legacy_params(request), legacy=True)
    background.add_task(usage.record, answer.usage)
    return JSONResponse(answer.body)  # FastAPI attaches ``background``


async def legacy_health(request: Request) -> JSONResponse:
    """No key: ``{"status": "ok"}`` once every pinned model is warm, 503 ``not_ready`` before.
    Deprecated in 0.2.0; use ``GET /readyz``."""
    models: PinnedModels | None = request.app.state.models
    if models is None or not models.ready:
        return http.render(request, retry_later(503, ErrorCode.NOT_READY, "The models are loading."))
    return JSONResponse({"status": "ok"})


async def legacy_status(request: Request) -> dict[str, Any]:
    """Models and readiness; scope ``recognize``. Deprecated in 0.2.0.

    The waiting requests, idle time and load error are the worker's, shared by every
    tenant: only a key with the ``operator`` scope sees them; any other key gets 0, 0 and
    null (the fields stay, as in 0.1.0)."""
    models: PinnedModels | None = request.app.state.models
    if models is None:
        return {"status": "not_ready", "models": [], "waiting": 0, "idle_secs": 0, "load_error": None}
    body: dict[str, Any] = {
        "status": "ready" if models.ready else "not_ready",
        "models": models.ids,
        "waiting": 0,
        "idle_secs": 0,
        "load_error": None,
    }
    if request.state.principal.allows("operator"):
        body.update(waiting=models.waiting, idle_secs=int(models.idle_secs), load_error=models.load_error)
    return body


app = create_app()

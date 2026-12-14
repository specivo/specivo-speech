"""The API process: ``/v1``, the probes, and (with ``API_DOCS_ENABLED``) ``/v1/openapi.json``.

The realtime recognizer is a separate process (``specivo_speech.realtime``).
"""

import asyncio
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

from specivo_speech.api.blobs import close_blob_io, get_blob_store
from specivo_speech.api.upload_limits import JsonBodyLimit, UploadLimits
from specivo_speech.api.v1 import docs, http, observe, security
from specivo_speech.api.v1.openapi import ROUTERS
from specivo_speech.api.v1.routers import service
from specivo_speech.api.v1.services import status
from specivo_speech.api.v1.services.forms import MAX_JSON_BODY
from specivo_speech.core import metrics, observability, pools, spool
from specivo_speech.core.release import release_version
from specivo_speech.core.settings import Settings, get_settings
from specivo_speech.store import engine

# A readiness probe waits this long for the check on the event loop (then: not ready).
READY_TIMEOUT_SECS = 3.0


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    settings.require_database_password()
    spool.use_directory(settings.upload_spool_dir)
    check_catalogue(settings)

    # Migrate (advisory-locked: other processes may start at the same time), or refuse to
    # start on an old schema when MIGRATE_ON_START is off.
    from specivo_speech.store.migrate import prepare_schema

    await asyncio.to_thread(prepare_schema, settings.migrate_on_start)

    observed = observability.start("api", settings, _ready_from_thread(app, asyncio.get_running_loop()))
    prime_metrics(app, settings.inference_pool_names())
    try:
        yield
    finally:
        observed.stop()
        close_blob_io()
        await engine.dispose_async()


def check_catalogue(settings: Settings) -> None:
    """The model catalogue with the deployment's overlay, and the routing rules against it: an
    invalid one stops the start."""
    from specivo_speech.pipeline.planner import check_rules
    from specivo_speech.registry import catalogue

    check_rules(settings.routing_rules, catalogue.cached(settings.models_overlay_dir).entries)


def prime_metrics(app: FastAPI, inference_pools: Sequence[str] = (pools.INFERENCE,)) -> None:
    """The series this process exports, at 0 before its first request (``core.metrics.prime``):
    its routes, rate limits and the jobs it can submit (into ``inference_pools`` and ``media``)."""
    observe.prime(app)
    security.prime_metrics(webhook_sends=True)
    metrics.prime(metrics.JOBS_SUBMITTED, pools.job_types_in((*inference_pools, pools.MEDIA)))


def _ready_from_thread(app: FastAPI, loop: asyncio.AbstractEventLoop) -> Callable[[], bool]:
    """``/readyz`` of the probe server (``METRICS_PORT``, its own thread): the same check
    as the API's ``/readyz``, run on the API's event loop."""

    def ready() -> bool:
        store = get_blob_store(_settings(app))
        future = asyncio.run_coroutine_threadsafe(status.READY.ready(store), loop)
        try:
            return future.result(timeout=READY_TIMEOUT_SECS)
        except TimeoutError:
            future.cancel()
            return False

    return ready


# The routes that receive an upload (multipart bodies only).
UPLOAD_PATHS = frozenset({"/v1/files", "/v1/transcriptions"})
# The routes that limit their body themselves: uploads (a JSON body there too), and the audio of
# recognize, which the local profile adds to this app.
OWN_BODY_LIMITS = UPLOAD_PATHS | {"/v1/recognize"}


def build_app(lifespan: Callable[[FastAPI], AbstractAsyncContextManager[None]]) -> http.SpeechAPI:
    """The API's app with ``lifespan`` (the API process; the local profile adds the recognize
    routes and has a lifespan of its own).

    No CORS middleware: browsers on other origins get no access. A deployment that needs
    cross-origin access adds it at its reverse proxy. FastAPI's own docs routes are off
    (no HTML API browser: no third-party script is served); /v1/openapi.json is api.v1.docs."""
    app = http.SpeechAPI(
        title="Specivo Speech API",
        version=release_version(),
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_api_route("/robots.txt", robots_txt, methods=["GET"], include_in_schema=False)
    app.add_middleware(JsonBodyLimit, limit=MAX_JSON_BODY, exempt=OWN_BODY_LIMITS)
    app.add_middleware(UploadLimits, paths=UPLOAD_PATHS, limits=lambda: _settings(app))
    http.install(app)
    app.include_router(service.probes)
    for router in ROUTERS:
        app.include_router(router, prefix="/v1")
    app.include_router(docs.router)
    return app


async def robots_txt():
    return PlainTextResponse("User-agent: *\nDisallow: /\n")


def _settings(app: FastAPI) -> Settings:
    """The settings the routes see (also when a test overrides the dependency)."""
    return app.dependency_overrides.get(get_settings, get_settings)()


app = build_app(lifespan)

"""The API process: ``/v1``, the probes, and (with ``API_DOCS_ENABLED``) ``/v1/openapi.json``.

The realtime recognizer is a separate process (``specivo_speech.realtime``).
"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from specivo_speech.api.blobs import close_blob_io
from specivo_speech.api.upload_limits import UploadLimits
from specivo_speech.api.v1 import docs, http
from specivo_speech.api.v1.openapi import ROUTERS, release_version
from specivo_speech.api.v1.routers import service
from specivo_speech.core.settings import get_settings
from specivo_speech.store import engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    settings.require_database_password()

    # Migrate (advisory-locked: other processes may start at the same time), or refuse to
    # start on an old schema when MIGRATE_ON_START is off.
    from specivo_speech.store.migrate import prepare_schema

    await asyncio.to_thread(prepare_schema, settings.migrate_on_start)

    yield
    close_blob_io()
    await engine.dispose_async()


# No CORS middleware: browsers on other origins get no access. A deployment that needs
# cross-origin access adds it at its reverse proxy. FastAPI's own docs routes are off
# (no HTML API browser: no third-party script is served); /v1/openapi.json is api.v1.docs.
app = FastAPI(
    title="Specivo Speech API",
    version=release_version(),
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.middleware("http")
async def add_noindex_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    return PlainTextResponse("User-agent: *\nDisallow: /\n")


# The routes that receive an upload (multipart bodies only).
UPLOAD_PATHS = frozenset({"/v1/files", "/v1/transcriptions"})


def _settings():
    """The settings the routes see (also when a test overrides the dependency)."""
    return app.dependency_overrides.get(get_settings, get_settings)()


app.add_middleware(
    UploadLimits,
    paths=UPLOAD_PATHS,
    max_body=lambda: _settings().max_upload_bytes,
    max_active=lambda: _settings().max_concurrent_uploads,
)
# Added last, so it runs first: every answer, also the upload limits', gets a request id.
http.install(app)

app.include_router(service.probes)
for _router in ROUTERS:
    app.include_router(_router, prefix="/v1")
app.include_router(docs.router)

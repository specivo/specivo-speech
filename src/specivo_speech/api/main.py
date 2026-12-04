import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from specivo_speech.api.blobs import close_blob_io
from specivo_speech.api.routers import admin, files, health, models_router
from specivo_speech.api.upload_limits import UploadLimits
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
# cross-origin access adds it at its reverse proxy.
app = FastAPI(
    title="Remote Transcribe API",
    description="REST API for transcribing audio and video files.",
    version="1.0.0",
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


API_PREFIX = "/api/v1"


def _settings():
    """The settings the routes see (also when a test overrides the dependency)."""
    return app.dependency_overrides.get(get_settings, get_settings)()


app.add_middleware(
    UploadLimits,
    paths={f"{API_PREFIX}/files/upload"},
    max_body=lambda: _settings().max_upload_bytes,
    max_active=lambda: _settings().max_concurrent_uploads,
)

app.include_router(health.router, prefix=API_PREFIX)
app.include_router(files.router, prefix=API_PREFIX)
app.include_router(admin.router, prefix=API_PREFIX)
app.include_router(models_router.router, prefix=API_PREFIX)

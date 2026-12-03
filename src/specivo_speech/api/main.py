import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from specivo_speech.api.database import init_db
from specivo_speech.api.routers import (
    admin,
    files,
    health,
    logs,
    models_router,
    queues,
    settings_router,
)
from specivo_speech.core.settings import get_settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    settings.require_database_password()

    # Verify database connection
    await init_db()

    # Bring the schema up to date (advisory-locked, so the daemon may run it too)
    if settings.migrate_on_start:
        from specivo_speech.store.migrate import run_migrations

        await asyncio.to_thread(run_migrations, settings.psycopg_params())

    # Ensure the upload and transcript directories exist
    Path(settings.uploads_dir).mkdir(parents=True, exist_ok=True)
    Path(settings.transcripts_dir).mkdir(parents=True, exist_ok=True)

    yield


# No CORS middleware: browsers on other origins get no access. A deployment that needs
# cross-origin access adds it at its reverse proxy.
app = FastAPI(
    title="Remote Transcribe API",
    description="REST API for managing audio/video transcription queues and files.",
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

app.include_router(health.router, prefix=API_PREFIX)
app.include_router(queues.router, prefix=API_PREFIX)
app.include_router(files.router, prefix=API_PREFIX)
app.include_router(logs.router, prefix=API_PREFIX)
app.include_router(admin.router, prefix=API_PREFIX)
app.include_router(models_router.router, prefix=API_PREFIX)
app.include_router(settings_router.router, prefix=API_PREFIX)

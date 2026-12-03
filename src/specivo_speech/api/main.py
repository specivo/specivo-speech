import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader

from specivo_speech.api.database import init_db
from specivo_speech.api.routers import (
    admin,
    files,
    health,
    logs,
    models_router,
    queues,
    segments,
    settings_router,
    speakers,
)
from specivo_speech.core.settings import get_settings

_BASE_DIR = Path(__file__).resolve().parent
_templates = Environment(
    loader=FileSystemLoader(str(_BASE_DIR / "templates")),
    autoescape=True,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    settings.require_database_password()

    # Verify database connection
    await init_db()

    from specivo_speech.api.auth import legacy_key_accepted

    if settings.api_key and not legacy_key_accepted(settings):
        logging.getLogger("api").warning(
            "API_KEY is the default development key and ENVIRONMENT is not 'development': "
            "it is refused. Set a real API_KEY or use keys from `specivo-speech keys`."
        )

    # Bring the schema up to date (advisory-locked, so the daemon may run it too)
    if settings.migrate_on_start:
        from specivo_speech.store.migrate import run_migrations

        await asyncio.to_thread(run_migrations, settings.psycopg_dsn)

    # Ensure upload, transcript, and samples directories exist
    Path(settings.upload_dir).mkdir(parents=True, exist_ok=True)
    Path(settings.transcript_dir).mkdir(parents=True, exist_ok=True)
    Path(settings.samples_dir).mkdir(parents=True, exist_ok=True)

    yield


app = FastAPI(
    title="Remote Transcribe API",
    description="REST API for managing audio/video transcription queues and files.",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_noindex_header(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    return PlainTextResponse("User-agent: *\nDisallow: /\n")


if get_settings().web_ui_enabled:
    app.mount("/static", StaticFiles(directory=str(_BASE_DIR / "static")), name="static")

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def index():
        settings = get_settings()
        template = _templates.get_template("index.html")
        return HTMLResponse(template.render(api_key=settings.api_key))

    @app.get("/settings", response_class=HTMLResponse, include_in_schema=False)
    async def settings_page():
        settings = get_settings()
        template = _templates.get_template("settings.html")
        return HTMLResponse(template.render(api_key=settings.api_key))

    @app.get("/files/{file_id}", response_class=HTMLResponse, include_in_schema=False)
    async def file_detail_page(file_id: str):
        settings = get_settings()
        template = _templates.get_template("file_detail.html")
        return HTMLResponse(template.render(api_key=settings.api_key, file_id=file_id))


API_PREFIX = "/api/v1"

app.include_router(health.router, prefix=API_PREFIX)
app.include_router(queues.router, prefix=API_PREFIX)
app.include_router(files.router, prefix=API_PREFIX)
app.include_router(logs.router, prefix=API_PREFIX)
app.include_router(speakers.router, prefix=API_PREFIX)
app.include_router(segments.router, prefix=API_PREFIX)
app.include_router(admin.router, prefix=API_PREFIX)
app.include_router(models_router.router, prefix=API_PREFIX)
app.include_router(settings_router.router, prefix=API_PREFIX)

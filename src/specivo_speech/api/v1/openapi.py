"""The OpenAPI document of ``/v1``: built from the routers, finished here, checked in.

FastAPI generates the operations and the schemas. This module adds what it cannot
infer: the bearer scheme with each route's scope, the one error body on every error
status (replacing FastAPI's own validation error schema), the ``X-Request-Id`` and
``Retry-After`` headers, and the request bodies of routes that take JSON or multipart.

``python -m specivo_speech.api.v1.openapi`` writes ``schemas/openapi-v1.json``;
``--check`` fails when the checked-in file differs (``make openapi``, ``make lint``).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.openapi.utils import get_openapi
from pydantic.json_schema import models_json_schema

from specivo_speech.api.v1.errors import RETRY_AFTER_STATUSES, ErrorBody
from specivo_speech.api.v1.routers import files, jobs, service, transcriptions, transcripts
from specivo_speech.api.v1.schemas.files import FileUploadForm
from specivo_speech.api.v1.schemas.transcriptions import TranscriptionForm, TranscriptionOptions, TranscriptionRequest

API_VERSION = "1"
DOCUMENT = Path("schemas/openapi-v1.json")
SCHEME = "bearerAuth"

DESCRIPTION = """\
Self-hosted speech-to-text. Upload media (`POST /v1/files`), create a transcription job
(`POST /v1/transcriptions`), follow it (`GET /v1/jobs/{id}`), read the transcript.

- **Keys:** `Authorization: Bearer ssk_...`. A key belongs to one tenant and sees only that
  tenant's resources; another tenant's id answers 404 like an unknown one. Each operation
  names its scope in `security` and `x-required-scope`: `read`; `batch` (implies `read`);
  a tenant's `admin` (everything of its own tenant); `operator` (deployment-wide views only,
  never implied by `admin`).
- **Errors:** every error status has the same body (`ErrorBody`); clients switch on
  `error.code`. Every response carries `X-Request-Id` (sent by the client, 1 to 128 of
  `A-Z a-z 0-9 . _ : -`, or generated).
- **Lists:** `?limit=` (default 50, at most 200) and `?cursor=`; `{"data": [...],
  "next_cursor": ...}`, newest first by id.
- **Compatibility:** inside `/v1` fields, values of open lists (error codes, warning codes,
  event kinds) and endpoints are only added. Request bodies refuse unknown fields.
"""

ROUTERS: tuple[APIRouter, ...] = (
    files.router,
    transcriptions.router,
    jobs.router,
    transcripts.router,
    service.router,
)

EXTRA_MODELS = (FileUploadForm, TranscriptionOptions, TranscriptionRequest, TranscriptionForm)

_REF = "#/components/schemas/{model}"
_REQUEST_ID_HEADER = {"$ref": "#/components/headers/XRequestId"}
_RETRY_AFTER_HEADER = {"$ref": "#/components/headers/RetryAfter"}
_REPLAYED_HEADER = {"$ref": "#/components/headers/IdempotencyReplayed"}


def contract_app() -> FastAPI:
    """An app with the ``/v1`` routes and the probes, for the document."""
    app = FastAPI(title="Specivo Speech API", version=API_VERSION, description=DESCRIPTION)
    app.include_router(service.probes)
    for router in ROUTERS:
        app.include_router(router, prefix="/v1")
    return app


def build() -> dict[str, Any]:
    app = contract_app()
    doc = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version="3.1.0",
        description=app.description,
        routes=app.routes,
    )
    components = doc.setdefault("components", {})
    _add_models(components)
    components["securitySchemes"] = {
        SCHEME: {"type": "http", "scheme": "bearer", "description": "An API key, `ssk_...`."}
    }
    components["headers"] = _headers()
    components["parameters"] = {"XRequestId": _request_id_parameter()}
    for operations in doc["paths"].values():
        for operation in operations.values():
            _finish_operation(operation)
    _drop_validation_schemas(components["schemas"])
    return doc


def _add_models(components: dict[str, Any]) -> None:
    _, schema = models_json_schema([(m, "validation") for m in EXTRA_MODELS], ref_template=_REF)
    schemas = components.setdefault("schemas", {})
    for name, definition in schema.get("$defs", {}).items():
        schemas.setdefault(name, definition)
    schemas.setdefault("ErrorBody", ErrorBody.model_json_schema(ref_template=_REF))


def _headers() -> dict[str, Any]:
    return {
        "XRequestId": {
            "description": "The request's id: the client's `X-Request-Id` when valid, else generated.",
            "schema": {"type": "string", "minLength": 1, "maxLength": 128},
        },
        "RetryAfter": {
            "description": "Seconds to wait before trying again.",
            "schema": {"type": "integer", "minimum": 0},
        },
        "IdempotencyReplayed": {
            "description": "`true` when this is the stored answer of an earlier request with the same key.",
            "schema": {"type": "string", "enum": ["true"]},
        },
    }


def _request_id_parameter() -> dict[str, Any]:
    return {
        "name": "X-Request-Id",
        "in": "header",
        "required": False,
        "description": "Your id for this request (1 to 128 of `A-Z a-z 0-9 . _ : -`); "
        "otherwise one is generated. Returned in `X-Request-Id` and in error bodies.",
        "schema": {"type": "string", "minLength": 1, "maxLength": 128, "pattern": r"^[A-Za-z0-9._:-]+$"},
    }


def _finish_operation(operation: dict[str, Any]) -> None:
    scope = operation.get("x-required-scope")
    operation["security"] = [{SCHEME: [scope]}] if scope else []
    operation.setdefault("parameters", []).append({"$ref": "#/components/parameters/XRequestId"})
    replayable = operation.get("x-idempotent-create", False)
    for status, response in operation["responses"].items():
        headers = response.setdefault("headers", {})
        headers["X-Request-Id"] = _REQUEST_ID_HEADER
        code = int(status)
        if code in RETRY_AFTER_STATUSES or (replayable and code == 409):
            headers["Retry-After"] = _RETRY_AFTER_HEADER
        if replayable and 200 <= code < 300:
            headers["Idempotency-Replayed"] = _REPLAYED_HEADER


def _drop_validation_schemas(schemas: dict[str, Any]) -> None:
    """Every 422 uses ``ErrorBody``; FastAPI's own validation schemas must not be referenced."""
    for name in ("HTTPValidationError", "ValidationError"):
        schemas.pop(name, None)


def render(doc: dict[str, Any]) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write or check the /v1 OpenAPI document.")
    parser.add_argument("--check", action="store_true", help="fail when the checked-in document is out of date")
    parser.add_argument("--output", type=Path, default=DOCUMENT)
    args = parser.parse_args(argv)
    text = render(build())
    if args.check:
        current = args.output.read_text(encoding="utf-8") if args.output.exists() else ""
        if current != text:
            print(f"{args.output} is out of date: run `make openapi`", file=sys.stderr)
            return 1
        return 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

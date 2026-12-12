"""The OpenAPI document of ``/v1``: built from the routers, finished here, checked in.

FastAPI generates the operations and the schemas. This module adds what it cannot
infer: the bearer scheme with each route's scope, the one error body on every error
status (replacing FastAPI's own validation error schema), the ``X-Request-Id``,
``Retry-After`` and ``traceparent`` headers, and the request bodies of routes that take
JSON or multipart. ``info.version`` is the release; ``x-api-major`` the API's major.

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
from specivo_speech.api.v1.routers import (
    conversions,
    deletion_receipts,
    edits,
    files,
    jobs,
    recognize,
    service,
    transcriptions,
    transcripts,
    usage,
    vendor_credentials,
    webhooks,
)
from specivo_speech.api.v1.schemas.conversions import ConversionRequest
from specivo_speech.api.v1.schemas.edits import EditRequest
from specivo_speech.api.v1.schemas.files import FileFetchRequest, FileUploadForm
from specivo_speech.api.v1.schemas.transcriptions import TranscriptionForm, TranscriptionOptions, TranscriptionRequest
from specivo_speech.core.checked_in import write_or_check
from specivo_speech.core.release import release_version

API_MAJOR = 1
DOCUMENT = Path("schemas/openapi-v1.json")
SCHEME = "bearerAuth"

DESCRIPTION = """\
Self-hosted speech-to-text. Upload media (`POST /v1/files`), create a transcription job
(`POST /v1/transcriptions`), follow it at its `Location` (`GET /v1/jobs/{id}`), read the
transcript (`GET /v1/jobs/{id}/transcript`). A conversion job (`POST /v1/conversions`, added in
0.2.0) turns a file into checked audio for playback, recognition or the archive. An edit job
(`POST /v1/edits`, added in 0.2.0) silences, beeps or cuts time ranges and proves the result,
with a time map (`schemas/speech-time-map-1.json`). A short
phrase is recognised synchronously by `POST /v1/recognize`, which the realtime worker serves.

- **Keys:** `Authorization: Bearer ssk_...`. A key belongs to one tenant and sees only that
  tenant's resources; another tenant's id answers 404 like an unknown one. Each operation
  names its scope in `security` and `x-required-scope`: `read`; `batch` (implies `read`);
  `recognize`; a tenant's `admin` (everything of its own tenant); `operator` (deployment-wide views only,
  never implied by `admin`). The checks run in this order, before any lookup: the key
  (401; an address with too many failed keys gets 429 `rate_limited` first), its networks
  (403 `address_not_allowed`), its rate limits (429 `rate_limited`), the scope (403
  `insufficient_scope`).
- **Limits** (added in 0.3.0): a key's or tenant's requests per minute answer 429
  `rate_limited`; every answer to such a key carries the IETF `RateLimit-Policy` and
  `RateLimit` headers. A submit past the tenant's queue limits answers 429 `queue_full`,
  past its daily or monthly audio 429 `quota_exceeded`; an upload past its storage 413
  `too_large` with `details.quota`. Every 429 has `Retry-After`. `GET /v1/quotas` shows
  the limits and what is used, `GET /v1/usage` the usage sums.
- **Errors:** every error status has the same body (`ErrorBody`); clients switch on
  `error.code` and treat an unknown code by its status. Invalid fields come as
  `error.fields` with a short list of `code`s (`missing`, `unknown_field`, `invalid_type`,
  `invalid_value`, `too_short`, `too_long`, `out_of_range`, `invalid_json`).
- **Requests** refuse unknown fields and unknown query parameters (422 `invalid_params`), so
  an option is never silently ignored.
- **Creates** answer with `Location`, and take an `Idempotency-Key` (24 hours, per tenant
  and operation): a retry with the same key and request gets the same status and the
  resource as it is now (`Idempotency-Replayed: true`).
- **Lists:** `?limit=` (default 50, at most 200) and `?cursor=`; `{"data": [...],
  "next_cursor": ...}`, newest first by id. A page may hold fewer than `limit` items, even
  none, while `next_cursor` is set: stop only when it is null.
- **Headers:** every response carries `X-Request-Id` (yours when it is 1 to 128 of
  `A-Z a-z 0-9 . _ : -`, else generated). A W3C `traceparent` is accepted. `/v1` responses
  are `Cache-Control: no-store`.
- **Compatibility and the enum policy:** inside `/v1` fields, endpoints and values are only added. Responses are
  open objects (ignore fields you do not know). Enumerations that only grow are strings with
  their current values in `x-known-values` (job types, file roles, error, warning and event
  codes, stage names, flags): treat an unknown value as unknown. Closed for all of `/v1`:
  job and file `status`, `word_timings`, a stage's `status`, diarization modes, source
  retention, a file's `fetch.status`.
"""

ROUTERS: tuple[APIRouter, ...] = (
    files.router,
    transcriptions.router,
    conversions.router,
    edits.router,
    jobs.router,
    transcripts.router,
    service.router,
    webhooks.endpoints,
    webhooks.deliveries,
    deletion_receipts.router,
    usage.router,
    vendor_credentials.router,
)

EXTRA_MODELS = (
    FileUploadForm,
    FileFetchRequest,
    TranscriptionOptions,
    TranscriptionRequest,
    TranscriptionForm,
    ConversionRequest,
    EditRequest,
)


_REF = "#/components/schemas/{model}"
_REQUEST_ID_HEADER = {"$ref": "#/components/headers/XRequestId"}
_RETRY_AFTER_HEADER = {"$ref": "#/components/headers/RetryAfter"}
_REPLAYED_HEADER = {"$ref": "#/components/headers/IdempotencyReplayed"}
_ALLOW_HEADER = {"$ref": "#/components/headers/Allow"}
_RATE_LIMIT_HEADER = {"$ref": "#/components/headers/RateLimit"}
_RATE_LIMIT_POLICY_HEADER = {"$ref": "#/components/headers/RateLimitPolicy"}


def contract_app() -> FastAPI:
    """An app with the ``/v1`` routes and the probes, for the document."""
    app = FastAPI(title="Specivo Speech API", version=release_version(), description=DESCRIPTION)
    app.include_router(service.probes)
    for router in ROUTERS:
        app.include_router(router, prefix="/v1")
    # Served by the realtime worker, not by the API process (see routers.recognize).
    app.include_router(recognize.router, prefix="/v1")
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
    doc["info"]["x-api-major"] = API_MAJOR
    components = doc.setdefault("components", {})
    _add_models(components)
    components["securitySchemes"] = {
        SCHEME: {"type": "http", "scheme": "bearer", "description": "An API key, `ssk_...`."}
    }
    components["headers"] = _headers()
    components["parameters"] = {"XRequestId": _request_id_parameter(), "Traceparent": _traceparent_parameter()}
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
        "Allow": {
            "description": "The methods the path takes.",
            "schema": {"type": "string"},
        },
        "RateLimit": {
            "description": "Only for a key or tenant with a requests-per-minute limit (IETF RateLimit header "
            "fields): per policy the requests left now and the seconds until the limit is whole again, e.g. "
            '`"key";r=59;t=1, "tenant";r=599;t=1`.',
            "schema": {"type": "string"},
        },
        "RateLimitPolicy": {
            "description": "Only for a key or tenant with a requests-per-minute limit: each policy's quota and "
            'window in seconds, e.g. `"key";q=60;w=60, "tenant";q=600;w=60`. `key`: the key\'s own limit; '
            "`tenant`: all keys of the tenant together (per API process). Sent once the key passed its "
            "networks: not on 403 `address_not_allowed` nor on the 429 of too many failed keys.",
            "schema": {"type": "string"},
        },
        "IdempotencyReplayed": {
            "description": "`true`: the answer of an earlier request with the same key (its status, the "
            "resource as it is now).",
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


def _traceparent_parameter() -> dict[str, Any]:
    return {
        "name": "traceparent",
        "in": "header",
        "required": False,
        "description": "W3C Trace Context: the request joins your trace when tracing is enabled.",
        "schema": {"type": "string", "maxLength": 55},
    }


def _finish_operation(operation: dict[str, Any]) -> None:
    scope = operation.get("x-required-scope")
    operation["security"] = [{SCHEME: [scope]}] if scope else []
    parameters = operation.setdefault("parameters", [])
    parameters.append({"$ref": "#/components/parameters/XRequestId"})
    parameters.append({"$ref": "#/components/parameters/Traceparent"})
    replayable = operation.get("x-idempotent-create", False)
    for status, response in operation["responses"].items():
        headers = response.setdefault("headers", {})
        headers["X-Request-Id"] = _REQUEST_ID_HEADER
        code = int(status)
        # A 409 that may pass by itself (a running request, a job not finished) has it too.
        if code in RETRY_AFTER_STATUSES or code == 409:
            headers["Retry-After"] = _RETRY_AFTER_HEADER
        if code == 405:
            headers["Allow"] = _ALLOW_HEADER
        if scope and code not in (401, 405):
            headers["RateLimit"] = _RATE_LIMIT_HEADER
            headers["RateLimit-Policy"] = _RATE_LIMIT_POLICY_HEADER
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
    return write_or_check(args.output, render(build()), check=args.check, target="openapi")


if __name__ == "__main__":
    sys.exit(main())

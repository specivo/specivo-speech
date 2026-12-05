"""``POST /v1/recognize`` and ``GET /v1/recognize/status``: their contracts, shared by the
realtime worker (which serves them) and the ``/v1`` document (which the API process builds).

The API process never serves these routes: it runs no model. ``router`` exists only for
``api.v1.openapi.contract_app``; the realtime worker registers its own endpoints with
``route_kwargs()`` and ``status_route_kwargs()`` (``realtime.main``), so both describe the
same operations.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query

from specivo_speech.api.v1.errors import ErrorCode, not_found
from specivo_speech.api.v1.routers._contract import OPERATOR, RECOGNIZE, route
from specivo_speech.api.v1.schemas.recognize import RecognizeQuery, RecognizeResult, RecognizeStatus, request_body

PATH = "/recognize"
STATUS_PATH = "/recognize/status"

DESCRIPTION = """\
A short phrase in, its text out, nothing stored: no audio or text is written to disk, to the
database or to the logs. Served by the realtime worker (`specivo-speech realtime`), which keeps
its pinned models loaded; a deployment's reverse proxy routes `/v1/recognize` to it. Added in
0.2.0 (it replaces `POST /api/v1/recognize`, removed in 0.3.0).

- **Routing:** `model` picks a pinned model; without it the pinned model covering `language`
  serves the request, else the first pinned one.
- **Backpressure:** one recognition per model at a time (with `REALTIME_SHARED_GATE`, one on
  the worker); at most `RECOGNIZE_MAX_WAITING` (2) requests wait, each at most
  `RECOGNIZE_WAIT_SECONDS` (2 s); beyond that 503 `busy` with `Retry-After`. Before the pinned
  models are warm: 503 `not_ready`.
- **Fairness between tenants** (added in 0.3.0): one tenant alone may fill the waiting room,
  but a request of another tenant then takes the place of that tenant's newest waiting request
  (which answers 503 `busy`) whenever that tenant holds at least two more places than the
  newcomer's (the running request counts as one). The model passes to the tenants in turn
  (the one served longest ago first), not in order of arrival.
- **Deadline:** `RECOGNIZE_DEADLINE_SECONDS` (8 s), `RECOGNIZE_LONG_DEADLINE_SECONDS` (20 s) for
  audio longer than one model window; then 504 `deadline_exceeded`.
- Audio below the silence level answers at once with `no_speech: true`.
- No side effects: no `Idempotency-Key`; a client may repeat the call. Each answered call writes
  one usage record (`kind: recognize`, model, audio and compute milliseconds; no content).
"""

ERRORS: dict[int, tuple[str, ...]] = {
    400: (ErrorCode.BAD_AUDIO,),
    408: (ErrorCode.REQUEST_TIMEOUT,),
    409: (ErrorCode.MODEL_NOT_LOADED,),
    413: (ErrorCode.TOO_LARGE,),
    415: (ErrorCode.UNSUPPORTED_MEDIA_TYPE,),
    429: (ErrorCode.QUOTA_EXCEEDED, ErrorCode.RATE_LIMITED),
    422: (
        ErrorCode.INVALID_PARAMS,
        ErrorCode.UNSUPPORTED_LANGUAGE,
        ErrorCode.MODEL_UNAVAILABLE,
    ),
    503: (ErrorCode.NOT_READY, ErrorCode.BUSY),
    504: (ErrorCode.DEADLINE_EXCEEDED,),
}


def route_kwargs() -> dict[str, Any]:
    """The keyword arguments of the route: scope `recognize`, errors, query, body, answer."""
    kwargs = route(scope=RECOGNIZE, errors=ERRORS, query=True)
    # The body is read by hand (raw audio or multipart): FastAPI cannot infer it.
    kwargs["openapi_extra"] = {**(kwargs["openapi_extra"] or {}), "requestBody": request_body()}
    return {
        "response_model": RecognizeResult,
        "summary": "Recognize a short phrase",
        "description": DESCRIPTION,
        "tags": ["recognize"],
        **kwargs,
    }


router = APIRouter()


@router.post(PATH, **route_kwargs())
async def recognize(query: Annotated[RecognizeQuery, Query()]) -> RecognizeResult:
    """Documentation only: the realtime worker serves this route."""
    raise not_found("route")


STATUS_DESCRIPTION = """\
The answering realtime worker's own state: each pinned model's readiness, waiting requests,
whether it is recognising, its idle time and load error, and the decode and body slots in use.
The `operator` scope only: the numbers are the worker's, shared by every tenant. Behind a proxy
with several realtime workers, each call reaches one of them. Served by the realtime worker,
like `POST /v1/recognize`; the API process answers 404. Added in 0.3.0 (it replaces
`GET /api/v1/recognize/status`, removed in 0.3.0).
"""


def status_route_kwargs() -> dict[str, Any]:
    """The keyword arguments of the status route: scope `operator`, the answer."""
    return {
        "response_model": RecognizeStatus,
        "summary": "Realtime worker status",
        "description": STATUS_DESCRIPTION,
        "tags": ["admin"],
        **route(scope=OPERATOR),
    }


@router.get(STATUS_PATH, **status_route_kwargs())
async def recognize_status() -> RecognizeStatus:
    """Documentation only: the realtime worker serves this route."""
    raise not_found("route")

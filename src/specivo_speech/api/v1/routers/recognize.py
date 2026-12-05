"""``POST /v1/recognize``: its contract, shared by the realtime worker (which serves it)
and the ``/v1`` document (which the API process builds).

The API process never serves this route: it runs no model. ``router`` exists only for
``api.v1.openapi.contract_app``; the realtime worker registers its own endpoint with
``ROUTE`` (``realtime.main``), so both describe the same operation.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query

from specivo_speech.api.v1.errors import ErrorCode, not_found
from specivo_speech.api.v1.routers._contract import RECOGNIZE, route
from specivo_speech.api.v1.schemas.recognize import RecognizeQuery, RecognizeResult, request_body

PATH = "/recognize"

DESCRIPTION = """\
A short phrase in, its text out, nothing stored: no audio or text is written to disk, to the
database or to the logs. Served by the realtime worker (`specivo-speech realtime`), which keeps
its pinned models loaded; a deployment's reverse proxy routes `/v1/recognize` to it. Added in
0.2.0 (it replaces `POST /api/v1/recognize`, removed in 0.3.0).

- **Routing:** `model` picks a pinned model; without it the pinned model covering `language`
  serves the request, else the first pinned one.
- **Backpressure:** one recognition per model at a time; at most `RECOGNIZE_MAX_WAITING` (2)
  requests wait, each at most `RECOGNIZE_WAIT_SECONDS` (2 s); beyond that 503 `busy` with
  `Retry-After`. Before the pinned models are warm: 503 `not_ready`.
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

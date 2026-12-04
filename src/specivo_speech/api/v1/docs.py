"""``/v1/openapi.json``: the API's document, when ``API_DOCS_ENABLED`` is on.

No key is needed: the document describes the public API, nothing of the deployment.
There is no HTML API browser: the service serves no third-party script, from a CDN or
from the package. Open the document in any OpenAPI viewer.
"""

from __future__ import annotations

import functools

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from specivo_speech.api.v1.errors import not_found
from specivo_speech.api.v1.settings import ApiSettings


def _enabled(settings: ApiSettings) -> None:
    """With ``API_DOCS_ENABLED`` off the route answers 404 like an unknown path."""
    if not settings.api_docs_enabled:
        raise not_found("route")


router = APIRouter(include_in_schema=False, dependencies=[Depends(_enabled)])


@functools.cache
def _document() -> dict:
    from specivo_speech.api.v1.openapi import build

    return build()


@router.get("/v1/openapi.json")
async def openapi_document() -> JSONResponse:
    return JSONResponse(_document())

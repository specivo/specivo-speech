"""What every ``/v1`` route declares beyond FastAPI: its scope, its error statuses,
whether it takes an ``Idempotency-Key``, and request bodies FastAPI cannot infer
(a route that takes JSON or multipart).

``route(...)`` returns the keyword arguments of a route decorator. The scope is kept
in the operation as ``x-required-scope``; ``api.v1.openapi`` turns it into the
operation's ``security`` and adds the error responses and the common headers.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Annotated, Any

from fastapi import Header, HTTPException, status

from specivo_speech.api.v1.errors import COMMON_STATUSES, STATUS_DESCRIPTIONS, ErrorBody

# Scopes as built: a tenant's `read` and `batch` (`batch` implies `read`), its `admin`
# (everything of its own tenant), and the deployment-wide `operator`.
READ = "read"
BATCH = "batch"
OPERATOR = "operator"

IDEMPOTENCY_KEY_MAX = 200


def route(
    *,
    scope: str | None,
    errors: Mapping[int, Iterable[str]] | None = None,
    request_body: dict[str, Any] | None = None,
    idempotent_create: bool = False,
    extra_responses: dict[int | str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """``errors``: the route's own error statuses, each with the codes it documents."""
    errors = errors or {}
    statuses = set(errors) | (set(COMMON_STATUSES) if scope else {500, 503})
    if idempotent_create:
        statuses |= {409, 422}
    responses: dict[int | str, dict[str, Any]] = {}
    for code in sorted(statuses):
        codes = sorted(errors.get(code, ()))
        description = STATUS_DESCRIPTIONS[code]
        if codes:
            description += " Codes: " + ", ".join(f"`{c}`" for c in codes) + "."
        responses[code] = {"model": ErrorBody, "description": description}
    responses.update(extra_responses or {})
    extra: dict[str, Any] = {}
    if scope:
        extra["x-required-scope"] = scope
    if idempotent_create:
        extra["x-idempotent-create"] = True
    if request_body:
        extra["requestBody"] = request_body
    return {"responses": responses, "openapi_extra": extra or None}


def not_built() -> HTTPException:
    """The contract stubs answer 501 until the routes are implemented."""
    return HTTPException(status_code=status.HTTP_501_NOT_IMPLEMENTED, detail="Not implemented yet")


IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=1,
        max_length=IDEMPOTENCY_KEY_MAX,
        pattern=r"^[\x21-\x7e]+$",
        description="Makes a retry of this create safe for 24 hours. Same key, same route and the same "
        "request: the first response again (header `Idempotency-Replayed: true`). Same key with a different "
        "request: 409 `idempotency_key_reused`. While the first request is still running: 409 "
        "`idempotency_key_in_progress` with `Retry-After`. Printable ASCII, 1 to 200 characters; keys are "
        "per tenant and route.",
    ),
]

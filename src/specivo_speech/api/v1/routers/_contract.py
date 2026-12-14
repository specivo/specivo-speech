"""What every ``/v1`` route declares beyond FastAPI: its scope (checked and documented
from one place), its error statuses, whether it is an idempotent create (with the
request body FastAPI cannot infer: JSON or multipart), and whether it takes a query.

``route(...)`` returns the keyword arguments of a route decorator: the key check of the
scope as a dependency, and ``x-required-scope`` in the operation, which
``api.v1.openapi`` turns into the operation's ``security``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Annotated, Any

from fastapi import Depends, Header, Request

from specivo_speech.api.v1.errors import (
    COMMON_STATUSES,
    STATUS_DESCRIPTIONS,
    ErrorBody,
    FieldCode,
    FieldError,
    invalid_params,
)
from specivo_speech.api.v1.security import (
    require_admin,
    require_batch,
    require_operator,
    require_read,
    require_recognize,
    require_webhooks,
)

# Scopes as built: a tenant's `read`, `batch` (`batch` implies `read`), `recognize`
# (the realtime worker) and `webhooks`, its `admin` (everything of its own tenant), and the
# deployment-wide `operator`.
READ = "read"
BATCH = "batch"
RECOGNIZE = "recognize"
OPERATOR = "operator"
WEBHOOKS = "webhooks"
ADMIN = "admin"

_CHECKS = {
    READ: require_read,
    BATCH: require_batch,
    RECOGNIZE: require_recognize,
    OPERATOR: require_operator,
    WEBHOOKS: require_webhooks,
    ADMIN: require_admin,
}

IDEMPOTENCY_KEY_MAX = 200


def route(
    *,
    scope: str | None,
    errors: Mapping[int, Iterable[str]] | None = None,
    create_body: dict[str, Any] | None = None,
    extra_responses: dict[int | str, dict[str, Any]] | None = None,
    query: bool = False,
) -> dict[str, Any]:
    """``errors``: the route's own error statuses, each with the codes it documents.
    ``create_body``: the route is an idempotent create with this request body.
    ``query``: the route takes a query model (which refuses unknown parameters itself);
    a route without one refuses every query parameter."""
    errors = errors or {}
    statuses = set(errors) | (set(COMMON_STATUSES) if scope else {500, 503})
    if create_body:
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
    dependencies = [] if query else [Depends(no_query)]
    if scope:
        extra["x-required-scope"] = scope
        dependencies.insert(0, Depends(_CHECKS[scope]))
    kwargs: dict[str, Any] = {"responses": responses, "dependencies": dependencies}
    if create_body:
        extra["x-idempotent-create"] = True
        extra["requestBody"] = create_body
    kwargs["openapi_extra"] = extra or None
    return kwargs


def no_query(request: Request) -> None:
    """A route without query parameters refuses any (a misspelt option is never ignored)."""
    if request.query_params:
        raise invalid_params(
            FieldError(location="query", field=name, code=FieldCode.UNKNOWN_FIELD, message="Unknown parameter.")
            for name in dict.fromkeys(request.query_params.keys())
        )


IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=1,
        max_length=IDEMPOTENCY_KEY_MAX,
        pattern=r"^[\x21-\x7e]+$",
        description="Makes a retry of this create safe for 24 hours. Same key, same operation and the same "
        "request: the first response's status with the resource as it is now (header "
        "`Idempotency-Replayed: true`; a file deleted since shows `deleted`, a deleted job answers 404). Same key "
        "with a different request: 409 `idempotency_key_reused`. While the first request is still running: 409 "
        "`idempotency_key_in_progress` with `Retry-After`, before the body is read. Only a 2xx is remembered: "
        "after an error the key is free again. Printable ASCII, 1 to 200 characters; keys are per tenant and "
        "operation.",
    ),
]

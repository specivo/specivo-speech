"""The key check of every ``/v1`` route: authentication, then the key's own limits, then the scope.

The order is fixed and comes before any lookup, so an answer never tells a caller
without the scope whether an id exists:

0. ``429 rate_limited``: the client address has failed too many key lookups lately
   (``AUTH_FAILURES_PER_MINUTE``, ``AUTH_FAILURE_BURST``); answered before the database
   is asked, except for a key that authenticated lately (see ``api.rate_limit``). Also
   before the database: a key its own limit refused in the last seconds gets the answer of
   step 3 again while its bucket is empty (``_refuse_again``).
1. ``401 unauthorized``: no key, or one that is unknown, revoked, expired or of a
   suspended tenant (``WWW-Authenticate: Bearer``). Counts as a failed lookup.
2. ``403 address_not_allowed``: the client address is outside the key's networks
   (``allowed_cidrs``; a ``local_only`` key: a loopback peer and no forwarding header,
   see ``api.auth``). The answer never lists the networks.
3. ``429 rate_limited``: the key's own ``rate_limits`` or its tenant's
   ``requests_per_minute`` quota is used up (``Retry-After``). Every answer to a key
   with such a limit carries ``RateLimit-Policy`` and ``RateLimit``.
4. ``403 insufficient_scope`` with ``details.required_scope``.

The client address is ``request.client.host`` (see ``api.auth`` for what a proxy must do).
Only a key that passed all checks has its ``last_used_at`` recorded.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from specivo_speech.api import rate_limit, throttle_audit
from specivo_speech.api.auth import KEY_CHECKS, Principal, Restriction, authenticate, check_restrictions, record_use
from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.api.v1.settings import ApiSettings
from specivo_speech.core import actor, keys, metrics
from specivo_speech.core.settings import Settings

# The throttle of failed key lookups (``speech_rate_limit_refusals_total{limit}``).
FAILED_KEYS = "failed_keys"

_bearer = HTTPBearer(auto_error=False, description="An API key, `ssk_...`.")


def unauthorized() -> ApiError:
    return ApiError(401, ErrorCode.UNAUTHORIZED, "A valid API key is required.", headers={"WWW-Authenticate": "Bearer"})


def _rate_limited(retry_after: int, headers: dict[str, str] | None = None) -> ApiError:
    return ApiError(
        429,
        ErrorCode.RATE_LIMITED,
        "Too many requests; retry after the time in Retry-After.",
        retryable=True,
        headers={**(headers or {}), "Retry-After": str(retry_after)},
    )


async def _authenticated(
    request: Request, token: str | None, host: str | None, settings: Settings
) -> tuple[Principal, str]:
    """The key's principal and the token's hash, behind the throttle of failed lookups by
    client address and the refusal of keys known to be out of their own limit. A missing
    token or one that is not shaped like a key costs no lookup: 401 at once, never counted."""
    if not token or not token.startswith(keys.KEY_PREFIX):
        raise unauthorized()
    key_hash = keys.hash_key(token)
    attempt = rate_limit.Attempt(host, key_hash, keys.key_prefix(token))
    budget = rate_limit.Budget(settings.auth_failures_per_minute, settings.auth_failure_burst)
    wait = rate_limit.AUTH_FAILURES.refused(attempt, budget)
    if wait is not None:
        metrics.RATE_LIMIT_REFUSALS.labels(FAILED_KEYS).inc()
        await throttle_audit.throttled(host, wait)
        raise _rate_limited(wait)
    _refuse_again(request, key_hash, host, settings)
    principal = await authenticate(token)
    if principal is None:
        rate_limit.REFUSED_KEYS.forget(key_hash)
        rate_limit.AUTH_FAILURES.failed(attempt, budget)
        raise unauthorized()
    rate_limit.AUTH_FAILURES.succeeded(key_hash)
    return principal, key_hash


def _limits(principal: Principal, settings: Settings) -> list[rate_limit.Limit]:
    return rate_limit.limits_of(
        principal.key_id, principal.rate_limits, principal.tenant.tenant_id, principal.tenant_quotas, settings
    )


def _refuse_again(request: Request, key_hash: str, host: str | None, settings: Settings) -> None:
    """429 without a lookup for a key its own limit refused lately and whose bucket is still
    empty. Elsewhere than where the key may be used the lookup decides, as without this."""
    principal = rate_limit.REFUSED_KEYS.get(key_hash)
    if principal is None or check_restrictions(principal, host, request.headers) is not None:
        return
    verdict = rate_limit.BUCKETS.still_refused(_limits(principal, settings), rate_limit.KEY_LIMIT)
    if verdict is not None:
        _answer(request, verdict)


def _within_rate(request: Request, principal: Principal, key_hash: str, settings: Settings) -> None:
    """Take a token from the key's and the tenant's buckets, or answer 429."""
    verdict = rate_limit.BUCKETS.check(_limits(principal, settings))
    if rate_limit.KEY_LIMIT in verdict.refused_by:
        rate_limit.REFUSED_KEYS.put(key_hash, principal)
    _answer(request, verdict)


def _answer(request: Request, verdict: rate_limit.Verdict) -> None:
    """The ``RateLimit`` headers go on the answer either way (``api.v1.http``); a refusal is
    counted and raised."""
    if verdict.headers:
        request.state.rate_limit_headers = {k: v for k, v in verdict.headers.items() if k != "Retry-After"}
    if not verdict.allowed:
        for name in verdict.refused_by:
            metrics.RATE_LIMIT_REFUSALS.labels(metrics.label(name)).inc()
        raise _rate_limited(verdict.retry_after, verdict.headers)


def require(scope: str) -> Callable[..., Awaitable[Principal]]:
    """Route dependency: a usable key of a tenant, allowed from here, with ``scope``."""

    async def check(
        request: Request,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)],
        settings: ApiSettings,
    ) -> Principal:
        host = request.client.host if request.client else None
        token = credentials.credentials if credentials else None
        principal, key_hash = await _authenticated(request, token, host, settings)
        restriction = check_restrictions(principal, host, request.headers)
        if restriction is Restriction.ADDRESS:
            raise ApiError(403, ErrorCode.ADDRESS_NOT_ALLOWED, "This key cannot be used from this address.")
        _within_rate(request, principal, key_hash, settings)
        if not principal.allows(scope):
            raise ApiError(
                403,
                ErrorCode.INSUFFICIENT_SCOPE,
                f"This key lacks the '{scope}' scope.",
                details={"required_scope": scope},
            )
        await record_use(principal)
        request.state.principal = principal
        actor.set_actor(actor.Actor(principal.key_id, host))
        return principal

    check.__name__ = f"require_{scope}"
    KEY_CHECKS.add(check)
    return check


require_read = require("read")
require_batch = require("batch")
require_operator = require("operator")
require_recognize = require("recognize")
require_webhooks = require("webhooks")
require_admin = require("admin")

WebhookAdmin = Annotated[Principal, Depends(require_webhooks)]

# The bucket of `test` and `redeliver` (``WEBHOOK_SENDS_PER_MINUTE``), per tenant.
WEBHOOK_SENDS = "webhook_sends"


async def require_webhook_send(request: Request, principal: WebhookAdmin, settings: ApiSettings) -> Principal:
    """A key with ``webhooks`` whose tenant has a token left for one more `test` or
    `redeliver` (they make the deployment call a receiver now), or 429 ``rate_limited``
    with ``Retry-After``; the bucket shows in the ``RateLimit`` headers as ``webhook_sends``."""
    per_minute = settings.webhook_sends_per_minute
    if per_minute <= 0:
        return principal
    verdict = rate_limit.BUCKETS.check([rate_limit.Limit(WEBHOOK_SENDS, principal.tenant.tenant_id, per_minute)])
    shown = {k: v for k, v in verdict.headers.items() if k != "Retry-After"}
    request.state.rate_limit_headers = rate_limit.merge_headers(
        getattr(request.state, "rate_limit_headers", None), shown
    )
    if not verdict.allowed:
        metrics.RATE_LIMIT_REFUSALS.labels(WEBHOOK_SENDS).inc()
        raise _rate_limited(verdict.retry_after, {**request.state.rate_limit_headers})
    return principal


Reader = Annotated[Principal, Depends(require_read)]
Writer = Annotated[Principal, Depends(require_batch)]
Operator = Annotated[Principal, Depends(require_operator)]
WebhookSender = Annotated[Principal, Depends(require_webhook_send)]
Admin = Annotated[Principal, Depends(require_admin)]


def prime_metrics(*, webhook_sends: bool) -> None:
    """``speech_rate_limit_refusals_total`` of every limit this process applies, at 0
    (``webhook_sends``: the API process, which serves `test` and `redeliver`)."""
    limits = [FAILED_KEYS, rate_limit.KEY_LIMIT, rate_limit.TENANT_LIMIT] + ([WEBHOOK_SENDS] if webhook_sends else [])
    metrics.prime(metrics.RATE_LIMIT_REFUSALS, [(name,) for name in limits])

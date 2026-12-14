"""``/v1/webhook-endpoints`` and ``/v1/webhook-deliveries`` (added in 0.2.0), scope ``webhooks``."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from fastapi.responses import JSONResponse, Response

from specivo_speech.api.v1.routers._contract import WEBHOOKS, route
from specivo_speech.api.v1.schemas.webhooks import (
    WebhookDelivery,
    WebhookDeliveryList,
    WebhookDeliveryQuery,
    WebhookEndpoint,
    WebhookEndpointCreate,
    WebhookEndpointList,
    WebhookEndpointUpdate,
    WebhookEndpointWithSecret,
    WebhookSecretRotation,
)
from specivo_speech.api.v1.security import WebhookAdmin
from specivo_speech.api.v1.services import webhooks
from specivo_speech.api.v1.services.webhook_sends import Sends
from specivo_speech.api.v1.settings import ApiSettings

endpoints = APIRouter(prefix="/webhook-endpoints", tags=["webhooks"])
deliveries = APIRouter(prefix="/webhook-deliveries", tags=["webhooks"])

_UNAVAILABLE = {503: ("webhooks_unavailable",)}
_ENDPOINT_LOCATION = {
    "Location": {"description": "The endpoint: `/v1/webhook-endpoints/{id}`.", "schema": {"type": "string"}}
}
_DELIVERY_LOCATION = {
    "Location": {"description": "The delivery: `/v1/webhook-deliveries/{id}`.", "schema": {"type": "string"}}
}


def _json(model: WebhookEndpointWithSecret | WebhookDelivery, status_code: int, location: str) -> JSONResponse:
    return JSONResponse(model.model_dump(mode="json"), status_code=status_code, headers={"Location": location})


@endpoints.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=WebhookEndpointWithSecret,
    summary="Register a webhook endpoint",
    **route(
        scope=WEBHOOKS,
        errors={400: (), 409: ("webhook_endpoint_limit",), 413: (), 422: ("invalid_params",), **_UNAVAILABLE},
        extra_responses={
            201: {"description": "The endpoint and its secret (shown once).", "headers": _ENDPOINT_LOCATION}
        },
    ),
)
async def create_endpoint(principal: WebhookAdmin, settings: ApiSettings, body: WebhookEndpointCreate) -> JSONResponse:
    """The URL is checked now (scheme, and every address the host resolves to, against the deployment's
    egress allowance narrowed to the tenant's own) and again at every delivery; a refused one is 422
    `invalid_params` on `url`. The answer carries the signing secret
    (`whsec_...`) once: store it. No `Idempotency-Key`: a repeated request makes a second endpoint
    (delete the one you do not use)."""
    created = await webhooks.create(principal.tenant, body, settings)
    return _json(created, 201, f"/v1/webhook-endpoints/{created.id}")


@endpoints.get("", response_model=WebhookEndpointList, summary="List webhook endpoints", **route(scope=WEBHOOKS))
async def list_endpoints(principal: WebhookAdmin) -> WebhookEndpointList:
    return await webhooks.list_endpoints(principal.tenant)


@endpoints.get(
    "/{endpoint_id}",
    response_model=WebhookEndpoint,
    summary="Get a webhook endpoint",
    **route(scope=WEBHOOKS, errors={404: (), 422: ()}),
)
async def get_endpoint(principal: WebhookAdmin, endpoint_id: uuid.UUID) -> WebhookEndpoint:
    return await webhooks.get(principal.tenant, endpoint_id)


@endpoints.patch(
    "/{endpoint_id}",
    response_model=WebhookEndpoint,
    summary="Change a webhook endpoint",
    **route(scope=WEBHOOKS, errors={400: (), 404: (), 413: (), 422: ("invalid_params",)}),
)
async def update_endpoint(
    principal: WebhookAdmin, settings: ApiSettings, endpoint_id: uuid.UUID, body: WebhookEndpointUpdate
) -> WebhookEndpoint:
    """Change the URL (checked again), the events or the description; `enabled: false` turns it off
    (`disabled_reason: api`), `enabled: true` turns it on again, also after the service turned it off
    for failing. Pending deliveries go to the URL as it is when they are attempted."""
    return await webhooks.update(principal.tenant, endpoint_id, body, settings)


@endpoints.delete(
    "/{endpoint_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a webhook endpoint",
    **route(scope=WEBHOOKS, errors={404: (), 422: ()}),
)
async def delete_endpoint(principal: WebhookAdmin, endpoint_id: uuid.UUID) -> Response:
    """The endpoint, its secret and its delivery log; pending deliveries are not sent."""
    await webhooks.delete(principal.tenant, endpoint_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@endpoints.post(
    "/{endpoint_id}/rotate-secret",
    response_model=WebhookEndpointWithSecret,
    summary="Rotate the signing secret",
    **route(scope=WEBHOOKS, errors={400: (), 404: (), 413: (), 422: (), **_UNAVAILABLE}),
)
async def rotate_secret(
    principal: WebhookAdmin,
    settings: ApiSettings,
    endpoint_id: uuid.UUID,
    body: WebhookSecretRotation | None = None,
) -> WebhookEndpointWithSecret:
    """A new secret, shown once. For 24 hours deliveries carry two signatures (new and old) in
    `webhook-signature`, so the receiver can switch without missing one; with
    `{"revoke_previous": true}` (added in 0.3.0) the old secret stops signing from the next attempt
    (one already in flight may still carry it)."""
    revoke = body.revoke_previous if body is not None else False
    return await webhooks.rotate_secret(principal.tenant, endpoint_id, settings, revoke_previous=revoke)


@endpoints.post(
    "/{endpoint_id}/revoke-previous-secret",
    response_model=WebhookEndpoint,
    summary="Stop the previous signing secret now",
    **route(scope=WEBHOOKS, errors={404: (), 422: ()}),
)
async def revoke_previous_secret(principal: WebhookAdmin, endpoint_id: uuid.UUID) -> WebhookEndpoint:
    """After a rotation, the replaced secret stops signing from the next attempt instead of 24 hours
    after the rotation (`previous_secret_expires_at` becomes null). Nothing changes without one. Added in 0.3.0."""
    return await webhooks.revoke_previous_secret(principal.tenant, endpoint_id)


@endpoints.post(
    "/{endpoint_id}/test",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=WebhookDelivery,
    summary="Send a ping event",
    **route(
        scope=WEBHOOKS,
        errors={404: (), 409: ("webhook_endpoint_disabled",), 422: (), 429: ("rate_limited",)},
        extra_responses={202: {"description": "The ping's delivery, `pending`.", "headers": _DELIVERY_LOCATION}},
    ),
)
async def test_endpoint(principal: WebhookAdmin, limit: Sends, endpoint_id: uuid.UUID) -> JSONResponse:
    """Queue a `ping` event to this endpoint (signed like every event); follow the delivery to see
    the receiver's answer. `test` and `redeliver` together are limited per tenant (the deployment's
    `WEBHOOK_SENDS_PER_MINUTE`, 10 by default; bucket `webhook_sends` in the `RateLimit` headers):
    beyond it 429 `rate_limited` with `Retry-After`. A call that queues no delivery (404, 409) does not
    count."""
    delivery = await webhooks.test(principal.tenant, endpoint_id, limit)
    return _json(delivery, 202, f"/v1/webhook-deliveries/{delivery.id}")


@deliveries.get(
    "",
    response_model=WebhookDeliveryList,
    summary="List webhook deliveries",
    **route(scope=WEBHOOKS, errors={400: (), 422: ()}, query=True),
)
async def list_deliveries(
    principal: WebhookAdmin, query: Annotated[WebhookDeliveryQuery, Query()]
) -> WebhookDeliveryList:
    """Newest first; filter by `job_id`, `file_id` or `transcript_id` (only one of them: else 400),
    `endpoint_id` and `status`. Kept 30 days by default."""
    return await webhooks.list_deliveries(principal.tenant, query)


@deliveries.get(
    "/{delivery_id}",
    response_model=WebhookDelivery,
    summary="Get a webhook delivery",
    **route(scope=WEBHOOKS, errors={404: (), 422: ()}),
)
async def get_delivery(principal: WebhookAdmin, delivery_id: uuid.UUID) -> WebhookDelivery:
    return await webhooks.get_delivery(principal.tenant, delivery_id)


@deliveries.post(
    "/{delivery_id}/redeliver",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=WebhookDelivery,
    summary="Send a delivery again",
    **route(
        scope=WEBHOOKS,
        errors={
            404: (),
            409: ("webhook_delivery_pending", "webhook_endpoint_disabled"),
            422: (),
            429: ("rate_limited",),
        },
        extra_responses={202: {"description": "The new delivery, `pending`.", "headers": _DELIVERY_LOCATION}},
    ),
)
async def redeliver(principal: WebhookAdmin, limit: Sends, delivery_id: uuid.UUID) -> JSONResponse:
    """A new delivery of the same event (the same `webhook-id` and body, a fresh signature) to the
    same endpoint, with a fresh retry schedule. Only once the original has ended (`succeeded` or
    `failed`): else 409 `webhook_delivery_pending`. Limited with `test` (`WEBHOOK_SENDS_PER_MINUTE`):
    429 `rate_limited`; a 404 or 409 does not count."""
    delivery = await webhooks.redeliver(principal.tenant, delivery_id, limit)
    return _json(delivery, 202, f"/v1/webhook-deliveries/{delivery.id}")

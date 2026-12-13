"""Webhook endpoints and deliveries: register, change, rotate, ping, list, redeliver.

The API never calls a receiver: it checks a URL (syntax, scheme and every address the
host resolves to, ``net.egress``) and writes rows; the housekeeper delivers. A
signing secret is made here, sealed with ``SPEECH_SECRET_KEY`` and answered once.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Connection

from specivo_speech.api.v1 import paging
from specivo_speech.api.v1.errors import (
    ApiError,
    ErrorCode,
    FieldCode,
    FieldError,
    bad_request,
    invalid_params,
    not_found,
    retry_later,
)
from specivo_speech.api.v1.render import webhook_delivery, webhook_endpoint
from specivo_speech.api.v1.schemas.webhooks import (
    WebhookDelivery,
    WebhookDeliveryList,
    WebhookDeliveryQuery,
    WebhookEndpoint,
    WebhookEndpointCreate,
    WebhookEndpointList,
    WebhookEndpointUpdate,
    WebhookEndpointWithSecret,
)
from specivo_speech.api.v1.services import audit_trail
from specivo_speech.api.v1.services.webhook_sends import SendLimit
from specivo_speech.core import webhook_events as events
from specivo_speech.core.ids import new_id
from specivo_speech.core.secrets import SecretBox, SecretUnavailable, secret_box
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.net import egress
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import tenants, webhook_deliveries, webhook_endpoints
from specivo_speech.store.repos.audit import Action
from specivo_speech.store.repos.webhook_deliveries import DeliveryFilter, NewDelivery
from specivo_speech.store.repos.webhook_endpoints import NewEndpoint, Rotation
from specivo_speech.store.rows import WebhookDeliveryRow, WebhookEndpointRow
from specivo_speech.webhooks import signing

# A deployment without SPEECH_SECRET_KEY: try again once it is set.
_UNAVAILABLE_RETRY_SECS = 300


def _box(settings: Settings) -> SecretBox:
    if not settings.webhooks_enabled:
        raise retry_later(
            503,
            ErrorCode.WEBHOOKS_UNAVAILABLE,
            "Webhooks are off in this deployment.",
            _UNAVAILABLE_RETRY_SECS,
        )
    current, previous = settings.secret_keys()
    box = secret_box(current, previous)
    if box is None:
        raise retry_later(
            503,
            ErrorCode.WEBHOOKS_UNAVAILABLE,
            "Webhooks are not configured on this deployment (no secret key).",
            _UNAVAILABLE_RETRY_SECS,
        )
    return box


_NOT_CALLABLE = "The URL's host does not resolve to an address this deployment calls."


async def _policy(tenant: TenantContext, settings: Settings) -> egress.EgressPolicy:
    """The deployment's egress allowance narrowed to the tenant's own (``tenants set --egress-allow``)."""
    async with abegin(tenant) as conn:
        row = await conn.run_sync(tenants.get_own, tenant)
    return egress.EgressPolicy.from_settings(settings).for_tenant(row.policy if row is not None else None)


async def _check_url(url: str, settings: Settings, tenant: TenantContext) -> None:
    """The registration check, off the event loop (it resolves the host)."""
    policy = await _policy(tenant, settings)
    try:
        await asyncio.to_thread(egress.check_url, url, policy)
    except egress.EgressRefused as exc:
        # A host that does not resolve and one that resolves to a refused address get the
        # same answer, so registration cannot map which internal names exist.
        hidden = exc.code in ("unresolvable", "address_not_allowed")
        message = _NOT_CALLABLE if hidden else str(exc)
        raise invalid_params(
            [FieldError(location="body", field="url", code=FieldCode.INVALID_VALUE, message=message)]
        ) from exc


def _endpoint(row: WebhookEndpointRow | None) -> WebhookEndpointRow:
    if row is None:
        raise not_found("webhook endpoint")
    return row


def _with_secret(row: WebhookEndpointRow, secret: bytes) -> WebhookEndpointWithSecret:
    return WebhookEndpointWithSecret(**webhook_endpoint(row).model_dump(), secret=signing.shown(secret))


# -- endpoints ----------------------------------------------------------------------


def _create(conn: Connection, tenant: TenantContext, new: NewEndpoint, limit: int) -> WebhookEndpointRow:
    # The tenant's row is locked first, so concurrent creates count one after the other
    # (the cap holds) and at most one of them makes itself the default.
    tenants.get_own(conn, tenant, lock=True)
    if webhook_endpoints.count(conn, tenant) >= limit:
        raise ApiError(409, ErrorCode.WEBHOOK_ENDPOINT_LIMIT, f"A tenant may have at most {limit} webhook endpoints.")
    if new.is_default:
        webhook_endpoints.clear_default(conn, tenant)
    row = webhook_endpoints.create(conn, tenant, new)
    audit_trail.record(
        conn,
        Action.WEBHOOK_ENDPOINT_CREATED,
        tenant,
        ("webhook_endpoint", row.id),
        events=new.events,
        enabled=True,
        default=new.is_default,
    )
    return row


async def create(tenant: TenantContext, body: WebhookEndpointCreate, settings: Settings) -> WebhookEndpointWithSecret:
    box = _box(settings)
    await _check_url(body.url, settings, tenant)
    endpoint_id, secret = new_id(), signing.new_secret()
    new = NewEndpoint(
        id=endpoint_id,
        url=body.url,
        description=body.description,
        events=[e.value for e in body.events],
        secret=signing.seal(box, secret, tenant.tenant_id, endpoint_id),
        is_default=body.default,
    )
    async with abegin(tenant) as conn:
        row = await conn.run_sync(_create, tenant, new, settings.webhook_max_endpoints_per_tenant)
    return _with_secret(row, secret)


async def get(tenant: TenantContext, endpoint_id: uuid.UUID) -> WebhookEndpoint:
    async with abegin(tenant) as conn:
        return webhook_endpoint(_endpoint(await conn.run_sync(webhook_endpoints.get, tenant, endpoint_id)))


async def list_endpoints(tenant: TenantContext) -> WebhookEndpointList:
    async with abegin(tenant) as conn:
        rows = await conn.run_sync(webhook_endpoints.list_for_tenant, tenant)
    return WebhookEndpointList(data=[webhook_endpoint(r) for r in rows])


_NOT_NULL = ("url", "events", "enabled", "default")


def _changes(body: WebhookEndpointUpdate) -> dict[str, Any]:
    given = body.model_dump(mode="json", exclude_unset=True)
    nulls = [name for name in _NOT_NULL if name in given and given[name] is None]
    if nulls:
        raise invalid_params(
            FieldError(location="body", field=n, code=FieldCode.INVALID_VALUE, message="May not be null.")
            for n in nulls
        )
    enabled = given.pop("enabled", None)
    if enabled is True:
        given |= {"enabled": True, "disabled_reason": None, "failing_since": None}
    elif enabled is False:
        given |= {"enabled": False, "disabled_reason": "api"}
    if "url" in given:  # a new receiver starts with a clean record
        given["failing_since"] = None
    if "default" in given:
        given["is_default"] = given.pop("default")
    return given


async def update(
    tenant: TenantContext, endpoint_id: uuid.UUID, body: WebhookEndpointUpdate, settings: Settings
) -> WebhookEndpoint:
    changes = _changes(body)
    if "url" in changes:
        await _check_url(changes["url"], settings, tenant)
    if not changes:
        return await get(tenant, endpoint_id)
    async with abegin(tenant) as conn:
        row = await conn.run_sync(_update, tenant, endpoint_id, changes)
    return webhook_endpoint(_endpoint(row))


def _update(
    conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID, changes: dict[str, Any]
) -> WebhookEndpointRow | None:
    if changes.get("is_default") is True:  # the tenant's row first, as every create locks it
        tenants.get_own(conn, tenant, lock=True)
        # Locked, 404 before anything changes: a concurrent delete cannot leave no default.
        _endpoint(webhook_endpoints.get(conn, tenant, endpoint_id, lock="update"))
        webhook_endpoints.clear_default(conn, tenant, keep=endpoint_id)
    row = _endpoint(webhook_endpoints.update_fields(conn, tenant, endpoint_id, changes))  # 404 rolls back
    audit_trail.record(
        conn,
        Action.WEBHOOK_ENDPOINT_UPDATED,
        tenant,
        ("webhook_endpoint", endpoint_id),
        fields=sorted(changes),
        enabled=changes.get("enabled"),
        default=changes.get("is_default"),
    )
    return row


def _delete(conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID) -> None:
    if not webhook_endpoints.delete_endpoint(conn, tenant, endpoint_id):
        raise not_found("webhook endpoint")
    audit_trail.record(conn, Action.WEBHOOK_ENDPOINT_DELETED, tenant, ("webhook_endpoint", endpoint_id))


async def delete(tenant: TenantContext, endpoint_id: uuid.UUID) -> None:
    """The endpoint and its delivery log go; pending deliveries are never sent."""
    async with abegin(tenant) as conn:
        await conn.run_sync(_delete, tenant, endpoint_id)


def _opens(box: SecretBox, row: WebhookEndpointRow) -> bool:
    try:
        signing.unseal(box, row.secret, row.tenant_id, row.id)
    except SecretUnavailable:
        return False
    return True


@dataclass(frozen=True)
class _NewSecret:
    sealed: str
    revoke_previous: bool


def _rotate(
    conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID, new: _NewSecret, box: SecretBox
) -> WebhookEndpointRow:
    row = _endpoint(webhook_endpoints.get(conn, tenant, endpoint_id, lock="update"))
    # A current secret sealed under a key that is gone could not sign: it is not kept.
    previous = row.secret if _opens(box, row) and not new.revoke_previous else None
    rotation = Rotation(secret=new.sealed, previous=previous, keep_secs=signing.PREVIOUS_SECRET_SECS)
    rotated = _endpoint(webhook_endpoints.rotate_secret(conn, tenant, endpoint_id, rotation))
    audit_trail.record(
        conn,
        Action.WEBHOOK_ENDPOINT_SECRET_ROTATED,
        tenant,
        ("webhook_endpoint", endpoint_id),
        previous_revoked=new.revoke_previous,
    )
    return rotated


async def rotate_secret(
    tenant: TenantContext, endpoint_id: uuid.UUID, settings: Settings, revoke_previous: bool = False
) -> WebhookEndpointWithSecret:
    """A new secret; the current one keeps signing for 24 hours (a third secret is never
    kept: a rotation within that time drops the oldest), or, with ``revoke_previous``,
    stops at once."""
    box = _box(settings)
    secret = signing.new_secret()
    new = _NewSecret(signing.seal(box, secret, tenant.tenant_id, endpoint_id), revoke_previous)
    async with abegin(tenant) as conn:
        row = await conn.run_sync(_rotate, tenant, endpoint_id, new, box)
    return _with_secret(row, secret)


def _revoke_previous(conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID) -> WebhookEndpointRow:
    before = _endpoint(webhook_endpoints.get(conn, tenant, endpoint_id, lock="update"))
    row = webhook_endpoints.revoke_previous_secret(conn, tenant, endpoint_id)
    if row is None:  # no previous secret: nothing changes, nothing is recorded
        return before
    audit_trail.record(conn, Action.WEBHOOK_ENDPOINT_PREVIOUS_SECRET_REVOKED, tenant, ("webhook_endpoint", endpoint_id))
    return row


async def revoke_previous_secret(tenant: TenantContext, endpoint_id: uuid.UUID) -> WebhookEndpoint:
    """The secret a rotation replaced stops signing now (a no-op without one)."""
    async with abegin(tenant) as conn:
        return webhook_endpoint(await conn.run_sync(_revoke_previous, tenant, endpoint_id))


def _enabled(row: WebhookEndpointRow) -> WebhookEndpointRow:
    if not row.enabled:
        raise ApiError(409, ErrorCode.WEBHOOK_ENDPOINT_DISABLED, "The webhook endpoint is turned off; enable it first.")
    return row


def _ping(conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID) -> WebhookDeliveryRow:
    endpoint = _enabled(_endpoint(webhook_endpoints.get(conn, tenant, endpoint_id)))
    event_id = new_id()
    new = NewDelivery(endpoint.id, event_id, events.PING, None, events.ping_body(event_id, endpoint.id))
    return webhook_deliveries.add(conn, tenant, new)


async def test(tenant: TenantContext, endpoint_id: uuid.UUID, limit: SendLimit) -> WebhookDelivery:
    return webhook_delivery(await limit.send(tenant, _ping, endpoint_id))


# -- a job's endpoint ---------------------------------------------------------------


def check_job_endpoint(conn: Connection, tenant: TenantContext, endpoint_id: uuid.UUID | None) -> None:
    """A job's ``webhook_endpoint_id`` must name an endpoint of the tenant (enabled or
    not): else 422 ``invalid_params`` on ``webhook_endpoint_id``."""
    if endpoint_id is None or webhook_endpoints.get(conn, tenant, endpoint_id) is not None:
        return
    message = "No webhook endpoint of this tenant has this id."
    error = FieldError(location="body", field="webhook_endpoint_id", code=FieldCode.INVALID_VALUE, message=message)
    raise invalid_params([error])


# -- deliveries ---------------------------------------------------------------------


async def list_deliveries(tenant: TenantContext, query: WebhookDeliveryQuery) -> WebhookDeliveryList:
    subjects = [i for i in (query.job_id, query.file_id, query.transcript_id) if i is not None]
    if len(subjects) > 1:
        raise bad_request("Pass only one of job_id, file_id and transcript_id.")
    filters = paging.digest(query.model_dump(mode="json", exclude={"limit", "cursor"}))
    before = paging.decode_id(query.cursor, filters)
    where = DeliveryFilter(
        endpoint_id=query.endpoint_id,
        subject_id=subjects[0] if subjects else None,
        status=query.status.value if query.status else None,
    )
    async with abegin(tenant) as conn:
        rows = await conn.run_sync(webhook_deliveries.page, tenant, where, before=before, limit=query.limit + 1)
    page, more = rows[: query.limit], len(rows) > query.limit
    cursor = paging.encode(page[-1].id, filters) if more else None
    return WebhookDeliveryList(data=[webhook_delivery(r) for r in page], next_cursor=cursor)


def _delivery(row: WebhookDeliveryRow | None) -> WebhookDeliveryRow:
    if row is None:
        raise not_found("webhook delivery")
    return row


async def get_delivery(tenant: TenantContext, delivery_id: uuid.UUID) -> WebhookDelivery:
    async with abegin(tenant) as conn:
        return webhook_delivery(_delivery(await conn.run_sync(webhook_deliveries.get, tenant, delivery_id)))


def _redeliver(conn: Connection, tenant: TenantContext, delivery_id: uuid.UUID) -> WebhookDeliveryRow:
    original = _delivery(webhook_deliveries.get(conn, tenant, delivery_id))
    if original.status == "pending":
        raise ApiError(
            409, ErrorCode.WEBHOOK_DELIVERY_PENDING, "The delivery is still being attempted; wait until it ends."
        )
    _enabled(_endpoint(webhook_endpoints.get(conn, tenant, original.endpoint_id)))
    new = NewDelivery(
        endpoint_id=original.endpoint_id,
        event_id=original.event_id,
        event_type=original.event_type,
        subject_id=original.subject_id,
        body=original.body,
        redelivery_of=original.id,
    )
    return webhook_deliveries.add(conn, tenant, new)


async def redeliver(tenant: TenantContext, delivery_id: uuid.UUID, limit: SendLimit) -> WebhookDelivery:
    """A new delivery of the same event (same ``webhook-id``, same body) to the same endpoint."""
    return webhook_delivery(await limit.send(tenant, _redeliver, delivery_id))

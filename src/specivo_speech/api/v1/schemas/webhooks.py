"""Webhook endpoints and deliveries (added in 0.2.0)."""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import Field, StringConstraints, field_validator

from specivo_speech.api.v1.schemas.common import (
    NO_CONTROLS,
    ListQuery,
    Page,
    RequestModel,
    ResponseModel,
    known_values,
    open_string,
)
from specivo_speech.core import webhook_events
from specivo_speech.core.webhook_events import PING, SUBSCRIBABLE


class WebhookEvent(StrEnum):
    """An event type an endpoint can receive."""

    JOB_SUCCEEDED = webhook_events.JOB_SUCCEEDED
    JOB_FAILED = webhook_events.JOB_FAILED
    JOB_CANCELLED = webhook_events.JOB_CANCELLED
    JOB_DELETED = webhook_events.JOB_DELETED
    FILE_EXPIRING = webhook_events.FILE_EXPIRING
    FILE_DELETED = webhook_events.FILE_DELETED
    TRANSCRIPT_DELETED = webhook_events.TRANSCRIPT_DELETED


EVENT_TYPES = (*SUBSCRIBABLE, PING)

WebhookUrl = Annotated[
    str,
    StringConstraints(min_length=1, max_length=2048),
    Field(
        description="Where events are POSTed. `https` only (a deployment may allow `http` to a receiver on "
        "its own machine). Every address the host resolves to must be public, unless the deployment allows "
        "the network (`EGRESS_ALLOW_CIDRS`); no user name or password, no fragment. Checked here and again "
        "at every delivery.",
        examples=["https://example.com/hooks/speech"],
    ),
]
Description = Annotated[
    str,
    StringConstraints(min_length=1, max_length=200, pattern=NO_CONTROLS),
    Field(description="A label for people (at most 200 characters)."),
]
Events = Annotated[
    list[WebhookEvent],
    Field(
        min_length=1,
        max_length=len(SUBSCRIBABLE),
        description="The event types this endpoint receives. Added in 0.3.0: `job.deleted` (a job record was "
        "deleted, by `DELETE /v1/jobs/{id}` or its expiry), `file.expiring` (before retention deletes a file; "
        "the deployment's `WEBHOOK_FILE_EXPIRING_HOURS`, 24 by default) and `file.deleted` (a file was deleted, "
        "by a client or its expiry). Added in 0.4.0: `transcript.deleted` (a transcript was deleted, by a client, "
        "with its job or at its expiry). Their `data` holds ids, the cause and times only.",
    ),
]
DEFAULT_TEXT = (
    "The tenant's default endpoint (added in 0.3.0): events of jobs that name no `webhook_endpoint_id`, and of "
    "their transcripts, and file events, go to the default alone when it subscribes to their type (also while it "
    "is disabled: then nothing is sent). Without a default, or for a type the default does not subscribe to, they "
    "go to every endpoint that receives them. "
    "Making one the default makes the previous default an ordinary endpoint."
)


def _unique(events: list[WebhookEvent] | None) -> list[WebhookEvent] | None:
    if events is not None and len(set(events)) != len(events):
        raise ValueError("each event type once")
    return events


class WebhookEndpointCreate(RequestModel):
    url: WebhookUrl
    events: Events
    description: Description | None = None
    default: bool = Field(default=False, description=DEFAULT_TEXT)

    _check_events = field_validator("events")(_unique)


class WebhookEndpointUpdate(RequestModel):
    """Only the fields given change. `enabled: true` turns an endpoint on again, also one the
    service turned off for failing."""

    url: WebhookUrl | None = None
    events: Events | None = None
    description: Description | None = None
    enabled: bool | None = None
    default: bool | None = Field(
        default=None, description="`true`: make it the tenant's default endpoint; `false`: no longer the default."
    )

    _check_events = field_validator("events")(_unique)


class WebhookSecretRotation(RequestModel):
    """Optional body of `rotate-secret` (added in 0.3.0)."""

    revoke_previous: bool = Field(
        default=False,
        description="`true`: the current secret (and any earlier one) stops signing from the next attempt, for a "
        "secret that leaked; attempts already in flight (at most the deployment's `WEBHOOK_TIMEOUT_SECS`) may "
        "still carry it. `false` (default): it keeps signing for 24 hours.",
    )


class DisabledReason(StrEnum):
    API = "api"
    FAILING = "failing"


class WebhookEndpoint(ResponseModel):
    """A registered receiver of a tenant's events. The signing secret is never shown here."""

    id: uuid.UUID
    url: str
    description: str | None
    events: list[str] = Field(description="Event types it receives.", json_schema_extra=known_values(SUBSCRIBABLE))
    enabled: bool
    disabled_reason: str | None = open_string(
        DisabledReason,
        "Why it is off: `api` (turned off through the API) or `failing` (only failed deliveries for "
        "the deployment's `WEBHOOK_DISABLE_AFTER_DAYS`, 3 by default). Null while enabled.",
    )
    previous_secret_expires_at: datetime | None = Field(
        description="After a rotation: when the old secret stops signing (deliveries carry both signatures until then)."
    )
    failing_since: datetime | None = Field(description="Start of the current run of failed deliveries, if any.")
    default: bool = Field(default=False, description=DEFAULT_TEXT)
    created_at: datetime
    updated_at: datetime


class WebhookEndpointWithSecret(WebhookEndpoint):
    """The endpoint with its signing secret: answered once, at creation and at rotation."""

    secret: str = Field(
        description="The signing secret, `whsec_` + base64 of 32 random bytes (Standard Webhooks). Shown only "
        "in this response: store it now. Verify `webhook-signature` with it."
    )


class WebhookEndpointList(ResponseModel):
    data: list[WebhookEndpoint] = Field(description="Every endpoint of the tenant, newest first.")


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class DeliveryError(StrEnum):
    HTTP_STATUS = "http_status"
    TIMEOUT = "timeout"
    CONNECTION_FAILED = "connection_failed"
    TLS_FAILED = "tls_failed"
    ADDRESS_NOT_ALLOWED = "address_not_allowed"
    SCHEME_NOT_ALLOWED = "scheme_not_allowed"
    UNRESOLVABLE = "unresolvable"
    INVALID_URL = "invalid_url"
    SECRET_UNAVAILABLE = "secret_unavailable"


class WebhookDelivery(ResponseModel):
    """One event sent to one endpoint, with its last attempt. The receiver's answer is kept
    only as its status and its first 200 characters."""

    id: uuid.UUID
    endpoint_id: uuid.UUID
    event_id: uuid.UUID = Field(description="The `webhook-id` header: the same on every attempt and redelivery.")
    event_type: str = open_string(EVENT_TYPES, "The event type.")
    job_id: uuid.UUID | None = Field(description="The job a `job.*` event is about (null for other events).")
    file_id: uuid.UUID | None = Field(
        default=None, description="The file a `file.*` event is about (null for other events). Added in 0.3.0."
    )
    transcript_id: uuid.UUID | None = Field(
        default=None,
        description="The transcript a `transcript.*` event is about (null for other events). Added in 0.4.0.",
    )
    status: str = open_string(
        DeliveryStatus,
        "`pending` (an attempt is due or running), `succeeded` (a 2xx answer), `failed` (the retry schedule ran out).",
    )
    attempts: int = Field(description="Attempts started so far, one that is running or was cut off included.")
    next_attempt_at: datetime | None = Field(description="While `pending`: when the next attempt is due.")
    last_attempt_at: datetime | None
    last_status_code: int | None = Field(description="HTTP status of the last attempt, if it got one.")
    last_error: str | None = open_string(DeliveryError, "Why the last attempt failed; null after a success.")
    last_response: str | None = Field(description="The first 200 characters of the last answer's body.")
    delivered_at: datetime | None
    redelivery_of: uuid.UUID | None = Field(description="The delivery this one sends again, if it is a redelivery.")
    created_at: datetime


WebhookDeliveryList = Page[WebhookDelivery]


class WebhookDeliveryQuery(ListQuery):
    """Filters of `GET /v1/webhook-deliveries`; all optional, combined with AND."""

    job_id: uuid.UUID | None = None
    file_id: uuid.UUID | None = Field(
        default=None, description="Deliveries of `file.*` events about this file. Not with `job_id`. Added in 0.3.0."
    )
    transcript_id: uuid.UUID | None = Field(
        default=None,
        description="Deliveries of `transcript.*` events about this transcript. Not with `job_id` or `file_id`. "
        "Added in 0.4.0.",
    )
    endpoint_id: uuid.UUID | None = None
    status: DeliveryStatus | None = None

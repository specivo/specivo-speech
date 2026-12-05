"""Shared pieces of the webhook tests: settings that allow a local receiver, a delivery
configuration, endpoint registration and direct row changes."""

from __future__ import annotations

import ipaddress
import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy import update

from specivo_speech.core.secrets import SecretBox
from specivo_speech.core.settings import Settings
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.tables import webhook_deliveries, webhook_endpoints
from specivo_speech.store.types import utcnow
from specivo_speech.webhooks.dispatch import DeliveryConfig
from specivo_speech.webhooks.egress import EgressPolicy
from tests.conftest import TEST_SECRET_KEY, auth_headers, get_test_settings

LOOPBACK = EgressPolicy(allow=(ipaddress.ip_network("127.0.0.0/8"),), http_loopback=True)


def local_settings(tmp_path: Any, **changes: Any) -> Settings:
    """The API's test settings with loopback allowed (the egress allowance a deployment
    whose receiver runs on the same machine sets)."""
    base = get_test_settings(tmp_path)
    update_ = {"egress_allow_cidrs": ("127.0.0.0/8",), "webhook_allow_http_loopback": True, **changes}
    return base.model_copy(update=update_)


def config(
    schedule: tuple[float, ...] = (0.0, 0.0), policy: EgressPolicy = LOOPBACK, box: SecretBox | None = None, **kw: Any
) -> DeliveryConfig:
    values: dict[str, Any] = {
        "box": box if box is not None else SecretBox(TEST_SECRET_KEY),
        "policy": policy,
        "timeout_secs": 5.0,
        "schedule": schedule,
        "concurrency": 16,  # a tenant may run 8 at once
        "per_endpoint": 4,
        "poll_secs": 0.05,
        "disable_after_secs": 3 * 86400,
        "keep_secs": 30 * 86400,
    }
    values.update(kw)
    return DeliveryConfig(**values)


async def register(
    client: AsyncClient, url: str, events: list[str] | None = None, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    body = {"url": url, "events": events or ["job.succeeded", "job.failed", "job.cancelled"]}
    resp = await client.post("/v1/webhook-endpoints", json=body, headers=headers or auth_headers())
    assert resp.status_code == 201, resp.text
    return resp.json()


def set_delivery(delivery_id: uuid.UUID | str, **values: Any) -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(
            update(webhook_deliveries).where(webhook_deliveries.c.id == uuid.UUID(str(delivery_id))).values(**values)
        )


def make_all_due() -> None:
    """Every pending delivery waiting for its backoff is due now."""
    with guard.unguarded(), begin() as conn:
        conn.execute(
            update(webhook_deliveries).where(webhook_deliveries.c.status == "pending").values(next_attempt_at=utcnow())
        )


def set_endpoint(endpoint_id: uuid.UUID | str, **values: Any) -> None:
    with guard.unguarded(), begin() as conn:
        conn.execute(
            update(webhook_endpoints).where(webhook_endpoints.c.id == uuid.UUID(str(endpoint_id))).values(**values)
        )

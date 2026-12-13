"""Settings of webhooks (part of ``core.settings``, which uses two of them as bases).

- ``SecretKeySettings``: the secret key that seals signing secrets.
- ``EgressSettings``: the egress rules (the deployment's allowance and what a tenant without
  its own gets). The API checks a URL against them at registration, the housekeeper again
  before it connects.
- ``WebhookApiSettings``: both of these and the per-tenant limits of the API (endpoints,
  test and redeliver calls).
- ``WebhookDeliverySettings``: both of these and delivery (the housekeeper).
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BeforeValidator, Field, SecretStr, field_validator, model_validator
from pydantic_settings import NoDecode

from specivo_speech.core.secret_files import secret_value
from specivo_speech.core.settings_base import COMMON_CONFIG, EnvFlag, SettingsBase

_COMMON = COMMON_CONFIG

# The retry schedule of a webhook delivery: seconds after each failed attempt (10 s,
# 1 min, 5 min, 30 min, 2 h, 6 h, 12 h; about 21 hours in all). Then it is `failed`.
DEFAULT_WEBHOOK_RETRY_SCHEDULE = "10,60,300,1800,7200,21600,43200"
# Shortest SPEECH_SECRET_KEY accepted (characters): `openssl rand -base64 32` gives 44.
SECRET_KEY_MIN_CHARS = 32


def _comma_list(value: Any) -> Any:
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    return value


class SecretKeySettings(SettingsBase):
    """``SPEECH_SECRET_KEY``: what seals the secrets stored in the database (webhook signing
    secrets, fetch URLs, vendor credentials). The API, the housekeeper and, for remote
    engines, the batch daemon read it."""

    model_config = _COMMON

    # The key that seals secrets stored in the database with AES-256-GCM. At least 32
    # characters; unset: webhook endpoints and vendor credentials cannot be created (503)
    # and nothing that needs a sealed secret is sent.
    speech_secret_key: SecretStr | None = Field(default=None, alias="SPEECH_SECRET_KEY")
    # Earlier keys (comma-separated) still opened, so the key can be rotated: set the new
    # key, list the old one here, and secrets sealed with it keep working.
    speech_previous_secret_keys: SecretStr | None = Field(default=None, alias="SPEECH_PREVIOUS_SECRET_KEYS")
    # Files that hold them instead (``core.secret_files``), read when the settings are.
    speech_secret_key_file: Path | None = Field(default=None, alias="SPEECH_SECRET_KEY_FILE")
    speech_previous_secret_keys_file: Path | None = Field(default=None, alias="SPEECH_PREVIOUS_SECRET_KEYS_FILE")

    @model_validator(mode="after")
    def _read_secret_keys(self) -> Self:
        self.speech_secret_key = key = secret_value(
            "SPEECH_SECRET_KEY", self.speech_secret_key, self.speech_secret_key_file
        )
        self.speech_previous_secret_keys = secret_value(
            "SPEECH_PREVIOUS_SECRET_KEYS", self.speech_previous_secret_keys, self.speech_previous_secret_keys_file
        )
        if key is not None and len(key.get_secret_value().strip()) < SECRET_KEY_MIN_CHARS:
            raise ValueError(f"SPEECH_SECRET_KEY must be at least {SECRET_KEY_MIN_CHARS} characters")
        return self

    def secret_keys(self) -> tuple[str | None, tuple[str, ...]]:
        """The current secret key (None when unset) and the earlier ones."""
        current = self.speech_secret_key.get_secret_value().strip() if self.speech_secret_key else None
        previous = self.speech_previous_secret_keys.get_secret_value() if self.speech_previous_secret_keys else ""
        return current, tuple(k.strip() for k in previous.split(",") if k.strip())


class EgressSettings(SettingsBase):
    """Where the service may send a request to (``net.egress``)."""

    model_config = _COMMON

    # Networks a webhook may call although they are private, loopback or link-local
    # (comma-separated CIDRs, e.g. 10.20.0.0/16). Only a deployment can allow them.
    egress_allow_cidrs: Annotated[tuple[str, ...], BeforeValidator(_comma_list), NoDecode] = Field(
        default=(), alias="EGRESS_ALLOW_CIDRS"
    )
    # Plain http:// endpoints, for a receiver on this machine only (every address of the
    # host loopback, and loopback allowed in EGRESS_ALLOW_CIDRS). Local development.
    webhook_allow_http_loopback: EnvFlag = Field(default=False, alias="WEBHOOK_ALLOW_HTTP_LOOPBACK")
    # What a tenant without its own egress allowance (``tenants set --egress-allow``) may
    # call of EGRESS_ALLOW_CIDRS: ``inherit`` all of it (the behaviour before 0.3.0), or
    # ``none`` (public addresses only). A tenant's own allowance only narrows the
    # deployment's, never widens it. Added in 0.3.0.
    egress_tenant_default: Literal["inherit", "none"] = Field(default="inherit", alias="EGRESS_TENANT_DEFAULT")

    @field_validator("egress_allow_cidrs")
    @classmethod
    def _networks(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        import ipaddress

        try:
            return tuple(str(ipaddress.ip_network(cidr, strict=False)) for cidr in v)
        except ValueError as exc:
            raise ValueError(f"EGRESS_ALLOW_CIDRS: {exc}") from exc


class WebhookApiSettings(SecretKeySettings, EgressSettings):
    """What the API reads: whether it takes endpoints, and how many of them and of their
    `test` and `redeliver` calls a tenant may have."""

    model_config = _COMMON

    # Take webhook endpoints. False answers 503 `webhooks_unavailable`; the local profile
    # sets it (it delivers none). Added in 0.4.0.
    webhooks_enabled: EnvFlag = Field(default=True, alias="WEBHOOKS_ENABLED")
    webhook_max_endpoints_per_tenant: int = Field(default=20, ge=1, le=1000, alias="WEBHOOK_MAX_ENDPOINTS_PER_TENANT")
    # `POST .../test` and `POST .../redeliver` of one tenant together, per minute over
    # all API processes (a bucket in the database, besides the general request limits); 0: no own
    # limit. Added in 0.3.0.
    webhook_sends_per_minute: int = Field(default=10, ge=0, le=100_000, alias="WEBHOOK_SENDS_PER_MINUTE")


class WebhookDeliverySettings(SecretKeySettings, EgressSettings):
    """What the housekeeper reads: it is the only process that delivers."""

    model_config = _COMMON

    # False: this housekeeper delivers none.
    webhook_delivery_enabled: EnvFlag = Field(default=True, alias="WEBHOOK_DELIVERY_ENABLED")
    # `file.expiring` this many hours before a file's `expires_at`, to tenants
    # with an endpoint subscribed to it; 0: never sent. Added in 0.3.0.
    webhook_file_expiring_hours: float = Field(default=24.0, ge=0, le=24 * 30, alias="WEBHOOK_FILE_EXPIRING_HOURS")
    # One attempt: connect, send and the answer's status, all within this time.
    webhook_timeout_secs: float = Field(default=10.0, ge=1, le=60, alias="WEBHOOK_TIMEOUT_SECS")
    webhook_retry_schedule: Annotated[tuple[float, ...], BeforeValidator(_comma_list), NoDecode] = Field(
        default=tuple(float(s) for s in DEFAULT_WEBHOOK_RETRY_SCHEDULE.split(",")),
        alias="WEBHOOK_RETRY_SCHEDULE",
    )
    # Deliveries in flight per housekeeper, and per endpoint over every housekeeper.
    webhook_concurrency: int = Field(default=8, ge=1, le=64, alias="WEBHOOK_CONCURRENCY")
    webhook_max_in_flight_per_endpoint: int = Field(default=4, ge=1, le=64, alias="WEBHOOK_MAX_IN_FLIGHT_PER_ENDPOINT")
    # How often the housekeeping looks for new events and due deliveries.
    webhook_poll_secs: float = Field(default=2.0, gt=0, le=60, alias="WEBHOOK_POLL_SECS")
    # An endpoint with nothing but failures for this long is turned off (`failing`).
    webhook_disable_after_days: float = Field(default=3.0, gt=0, alias="WEBHOOK_DISABLE_AFTER_DAYS")
    # Delivery rows are deleted this long after they were made.
    webhook_deliveries_keep_days: float = Field(default=30.0, gt=0, alias="WEBHOOK_DELIVERIES_KEEP_DAYS")

    @field_validator("webhook_retry_schedule")
    @classmethod
    def _schedule(cls, v: tuple[Any, ...]) -> tuple[float, ...]:
        delays = tuple(float(d) for d in v)
        if not delays or len(delays) > 20 or any(d < 0 or d > 7 * 86400 for d in delays):
            raise ValueError("WEBHOOK_RETRY_SCHEDULE: 1 to 20 comma-separated delays in seconds, each up to 7 days")
        return delays

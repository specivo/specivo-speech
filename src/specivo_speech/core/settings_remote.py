"""Settings of remote engines (part of ``core.settings``; the API and the batch daemon use
``RemoteEngineSettings`` as a base; ``RemoteCallSettings`` adds the secret key, read only
when a remote job runs or a credential is stored). Added in 0.4.0.

A remote engine sends prepared audio to a vendor's speech API. It is off by default and
takes deliberate changes at every level to use (``core.remote_policy``): this switch, a
vendor credential, the tenant's vendor allow-list and the key's own permission.
"""

from __future__ import annotations

import ipaddress
from typing import Annotated, Any

from pydantic import BeforeValidator, Field, field_validator
from pydantic_settings import NoDecode

from specivo_speech.core.settings_base import COMMON_CONFIG, EnvFlag, SettingsBase
from specivo_speech.core.settings_webhooks import SecretKeySettings


def _comma_list(value: Any) -> Any:
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    return value


class RemoteEngineSettings(SettingsBase):
    """Remote engines: the deployment's switch, where vendor calls may go, and their limits.

    The API reads the switch (planning, capabilities); an inference daemon reads all of it
    (it registers remote models and calls the vendor). No secret key here: a daemon reads it
    only for a job that runs a remote model (``RemoteCallSettings``), so an invalid key never
    stops a daemon that runs none.
    """

    model_config = COMMON_CONFIG

    # The deployment level: off, no remote model is registered, planned or called, whatever
    # the tenants, keys and requests say.
    remote_engines_enabled: EnvFlag = Field(default=False, alias="REMOTE_ENGINES_ENABLED")
    # Networks a deployment-wide vendor credential's endpoint may reach although they are
    # private, loopback or link-local (a self-hosted server on the operator's network). A
    # tenant's own credential reaches public addresses only. Cloud metadata addresses are
    # refused whatever this says.
    remote_engines_allow_cidrs: Annotated[tuple[str, ...], BeforeValidator(_comma_list), NoDecode] = Field(
        default=(), alias="REMOTE_ENGINES_ALLOW_CIDRS"
    )
    # Plain http:// endpoints for a deployment-wide credential, only when every address of the
    # host is loopback and loopback is in REMOTE_ENGINES_ALLOW_CIDRS. Local development and tests.
    remote_engines_allow_http_loopback: EnvFlag = Field(default=False, alias="REMOTE_ENGINES_ALLOW_HTTP_LOOPBACK")
    # One vendor call: connect within this, and the whole call within
    # REMOTE_REQUEST_BASE_SECS plus half the audio's duration, at most REMOTE_REQUEST_MAX_SECS.
    remote_connect_timeout_secs: float = Field(default=10.0, ge=1, le=120, alias="REMOTE_CONNECT_TIMEOUT_SECS")
    remote_request_base_secs: float = Field(default=60.0, ge=5, le=3600, alias="REMOTE_REQUEST_BASE_SECS")
    remote_request_max_secs: float = Field(default=1800.0, ge=10, le=6 * 3600, alias="REMOTE_REQUEST_MAX_SECS")
    # The largest answer read from a vendor; a longer one fails the call.
    remote_max_response_bytes: int = Field(
        default=8 * 1024 * 1024, ge=4096, le=256 * 1024 * 1024, alias="REMOTE_MAX_RESPONSE_BYTES"
    )

    @field_validator("remote_engines_allow_cidrs")
    @classmethod
    def _remote_networks(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        try:
            return tuple(str(ipaddress.ip_network(cidr, strict=False)) for cidr in v)
        except ValueError as exc:
            raise ValueError(f"REMOTE_ENGINES_ALLOW_CIDRS: {exc}") from exc


class RemoteCallSettings(RemoteEngineSettings, SecretKeySettings):
    """What a remote job (and ``specivo-speech remote``) needs: the remote engine settings
    and the secret key that opens (or seals) vendor credentials."""

    model_config = COMMON_CONFIG

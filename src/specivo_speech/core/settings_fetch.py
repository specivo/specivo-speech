"""Settings of fetch by URL (part of ``core.settings``; the API and the housekeeper use
``UrlFetchSettings`` as a base). Added in 0.4.0.

A file can be created from a URL instead of an upload: the API checks the URL against the
allow-lists and stores it sealed; the housekeeper fetches it. Off by default.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, field_validator, model_validator
from pydantic_settings import NoDecode

from specivo_speech.core.settings_base import COMMON_CONFIG, EnvFlag, SettingsBase


def _comma_list(value: Any) -> Any:
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    return value


class UrlFetchSettings(SettingsBase):
    """Fetch by URL (``POST /v1/files`` with JSON ``{"url": ...}``)."""

    model_config = COMMON_CONFIG

    # Off by default: without it `POST /v1/files` with a URL answers 422 `url_not_allowed`.
    url_fetch_enabled: EnvFlag = Field(default=False, alias="URL_FETCH_ENABLED")
    # The deployment's allow-list: comma-separated URL prefixes, each `https://host[:port]/path/`
    # (ending in "/", no query). A URL must start with one of them and with one of its
    # tenant's (`tenants set NAME --url-fetch-prefixes`). Empty: nothing can be fetched.
    url_fetch_prefixes: Annotated[tuple[str, ...], BeforeValidator(_comma_list), NoDecode] = Field(
        default=(), alias="URL_FETCH_PREFIXES"
    )
    # What a tenant without its own prefix list may fetch: `none` (nothing; the default) or
    # `inherit` (every prefix of URL_FETCH_PREFIXES).
    url_fetch_tenant_default: Literal["inherit", "none"] = Field(default="none", alias="URL_FETCH_TENANT_DEFAULT")
    # The largest body fetched; a longer one fails the file with `too_large`.
    url_fetch_max_bytes: int = Field(default=2 * 1024 * 1024 * 1024, ge=1024, alias="URL_FETCH_MAX_BYTES")
    # One attempt, from the DNS lookup to the last byte stored.
    url_fetch_timeout_secs: float = Field(default=1800.0, ge=5, le=6 * 3600, alias="URL_FETCH_TIMEOUT_SECS")
    # The longest wait for the server in any one step (connect, TLS, the answer's head, each read).
    url_fetch_read_timeout_secs: float = Field(default=30.0, ge=1, le=600, alias="URL_FETCH_READ_TIMEOUT_SECS")
    # Attempts per file: a connection failure, a timeout or a 5xx / 429 answer is tried again
    # (after 1, then 5 minutes, ...) until this many attempts were made.
    url_fetch_max_attempts: int = Field(default=3, ge=1, le=10, alias="URL_FETCH_MAX_ATTEMPTS")
    # Housekeeper: fetches in flight at once, and how often it looks for new ones.
    url_fetch_concurrency: int = Field(default=2, ge=1, le=32, alias="URL_FETCH_CONCURRENCY")
    url_fetch_poll_secs: float = Field(default=5.0, gt=0, le=300, alias="URL_FETCH_POLL_SECS")
    # Plain http:// prefixes, for a media server on this machine only (the prefix's host and
    # every address it resolves to loopback, and loopback in URL_FETCH_ALLOW_CIDRS). Local
    # development and tests; separate from the webhooks' WEBHOOK_ALLOW_HTTP_LOOPBACK.
    url_fetch_allow_http_loopback: EnvFlag = Field(default=False, alias="URL_FETCH_ALLOW_HTTP_LOOPBACK")
    # Networks a fetch may reach although they are private, loopback or link-local
    # (comma-separated CIDRs). Separate from EGRESS_ALLOW_CIDRS (webhooks) and from a tenant's
    # webhook allowance: a fetch reaches only public addresses and these. Cloud metadata
    # addresses are refused whatever this says.
    url_fetch_allow_cidrs: Annotated[tuple[str, ...], BeforeValidator(_comma_list), NoDecode] = Field(
        default=(), alias="URL_FETCH_ALLOW_CIDRS"
    )
    # The retention sweep fails a fetch still pending this long after the file was created
    # (also when the fetch loop is off) and clears its URL. Never shorter than the longest
    # a fetch can take with the attempts, timeouts and retry waits configured.
    url_fetch_max_age_secs: float = Field(default=86400.0, ge=3600, le=30 * 86400, alias="URL_FETCH_MAX_AGE_SECS")

    @field_validator("url_fetch_prefixes")
    @classmethod
    def _fetch_prefixes(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        from specivo_speech.core.url_prefixes import parse_prefix

        try:
            return tuple(parse_prefix(text, http_loopback=True).text for text in v)
        except ValueError as exc:
            raise ValueError(f"URL_FETCH_PREFIXES: {exc}") from exc

    @field_validator("url_fetch_allow_cidrs")
    @classmethod
    def _fetch_networks(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        import ipaddress

        try:
            return tuple(str(ipaddress.ip_network(cidr, strict=False)) for cidr in v)
        except ValueError as exc:
            raise ValueError(f"URL_FETCH_ALLOW_CIDRS: {exc}") from exc

    @model_validator(mode="after")
    def _http_prefixes(self) -> UrlFetchSettings:
        from specivo_speech.core.url_prefixes import parse_prefix

        for text in self.url_fetch_prefixes:
            try:
                parse_prefix(text, http_loopback=self.url_fetch_allow_http_loopback)
            except ValueError as exc:
                raise ValueError(f"URL_FETCH_PREFIXES: {exc}") from exc
        return self

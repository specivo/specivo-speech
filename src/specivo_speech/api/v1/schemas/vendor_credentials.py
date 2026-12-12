"""Vendor credentials of remote engines (added in 0.4.0): a tenant's own, write-only secret."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import Field, StringConstraints

from specivo_speech.api.v1.schemas.common import NO_CONTROLS, RequestModel, ResponseModel, open_string
from specivo_speech.core.remote_policy import REGION_PATTERN, VENDOR_PATTERN

Vendor = Annotated[
    str,
    StringConstraints(pattern=VENDOR_PATTERN),
    Field(
        description="The vendor key the catalogue's remote models and the tenant's allow-list use "
        "(lower-case letters, digits and `-`, 1 to 40).",
        examples=["example-vendor"],
    ),
]
Region = Annotated[
    str,
    StringConstraints(pattern=REGION_PATTERN),
    Field(description="The vendor region this credential targets; checked against the tenant's allowed regions."),
]


class VendorCredentialCreate(RequestModel):
    vendor: Vendor
    endpoint: str = Field(
        min_length=1,
        max_length=2048,
        description="The vendor API's base URL (the adapter appends its path, e.g. `/audio/transcriptions`). "
        "`https` only; every address the host resolves to must be public (a tenant's credential never reaches "
        "private networks). Checked here and before every call.",
        examples=["https://api.example.com/v1"],
    )
    secret: str = Field(
        min_length=1,
        max_length=4096,
        pattern=r"^[\x21-\x7e]+$",
        description="The vendor API key. Write-only: stored sealed with the deployment's secret key, never "
        "returned, logged or shown in an error.",
        json_schema_extra={"writeOnly": True, "format": "password"},
    )
    label: str | None = Field(
        default=None, min_length=1, max_length=100, pattern=NO_CONTROLS, description="A label for people."
    )
    region: Region | None = None


class VendorCredential(ResponseModel):
    """A credential without its secret."""

    id: uuid.UUID
    vendor: str
    scope: str = open_string(("tenant", "deployment"), "`tenant`: the tenant's own.")
    label: str | None = None
    endpoint: str
    region: str | None = None
    created_at: datetime
    updated_at: datetime


class VendorCredentialList(ResponseModel):
    """Every credential the tenant has (one per vendor), by vendor. Not paged."""

    data: list[VendorCredential]

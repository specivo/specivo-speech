"""``/v1/vendor-credentials`` (added in 0.4.0), scope ``admin``: the tenant's own vendor credentials."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse, Response

from specivo_speech.api.v1.routers._contract import ADMIN, route
from specivo_speech.api.v1.schemas.vendor_credentials import (
    VendorCredential,
    VendorCredentialCreate,
    VendorCredentialList,
)
from specivo_speech.api.v1.security import Admin
from specivo_speech.api.v1.services import vendor_credentials
from specivo_speech.api.v1.settings import ApiSettings

router = APIRouter(prefix="/vendor-credentials", tags=["remote engines"])

_LOCATION = {"Location": {"description": "`/v1/vendor-credentials`.", "schema": {"type": "string"}}}


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    response_model=VendorCredential,
    summary="Store a vendor credential",
    **route(
        scope=ADMIN,
        errors={
            400: (),
            403: ("policy_forbids_remote",),
            413: (),
            422: ("invalid_params",),
            503: ("remote_engines_unavailable",),
        },
        extra_responses={201: {"description": "The credential, without its secret.", "headers": _LOCATION}},
    ),
)
async def create_credential(principal: Admin, settings: ApiSettings, body: VendorCredentialCreate) -> JSONResponse:
    """The tenant's own credential for a remote engine's vendor; it replaces one the tenant had for that
    vendor and wins over the deployment's. Only when the deployment lets the tenant use credentials of its
    own and the key itself may send audio to remote engines (else 403 `policy_forbids_remote`, `details.level`
    `tenant` or `key`). The secret is write-only (never returned). The endpoint is one the deployment lists for
    the vendor (default the first; another is 422), and its region is the deployment's, never the tenant's;
    it must resolve to public addresses only, checked now and before every call. A credential alone sends
    nothing: the deployment (`REMOTE_ENGINES_ENABLED`), the tenant's vendor and region allow-lists and the
    key (`remote_allowed`) must all allow the vendor. Needs the deployment's secret key (else 503
    `remote_engines_unavailable`). Added in 0.4.0."""
    created = await vendor_credentials.create(principal, body, settings)
    return JSONResponse(
        created.model_dump(mode="json"), status_code=201, headers={"Location": "/v1/vendor-credentials"}
    )


@router.get("", response_model=VendorCredentialList, summary="List vendor credentials", **route(scope=ADMIN))
async def list_credentials(principal: Admin, settings: ApiSettings) -> VendorCredentialList:
    """The tenant's own credentials, by vendor, without their secrets, each with the region of its endpoint
    as the deployment lists it. The deployment's are not listed. Added in 0.4.0."""
    return await vendor_credentials.list_own(principal.tenant, settings)


@router.delete(
    "/{credential_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a vendor credential",
    **route(scope=ADMIN, errors={404: (), 422: ()}),
)
async def delete_credential(principal: Admin, credential_id: uuid.UUID) -> Response:
    """Delete one of the tenant's credentials. Jobs of the vendor then use the deployment's credential, if
    there is one. Deleting it does not delete what a vendor received. Added in 0.4.0."""
    await vendor_credentials.delete(principal.tenant, credential_id)
    return Response(status_code=204)

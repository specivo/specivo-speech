"""Health, readiness, models and the operator's status: the service around the jobs."""

from __future__ import annotations

from fastapi import APIRouter

from specivo_speech.api.schemas import AdminStatusResponse, ModelsListResponse
from specivo_speech.api.v1.routers._contract import OPERATOR, READ, not_built, route
from specivo_speech.api.v1.schemas.health import Liveness, Readiness

# Outside /v1: probes of load balancers and orchestrators.
probes = APIRouter(tags=["health"])
router = APIRouter()


@probes.get("/healthz", response_model=Liveness, summary="Liveness", **route(scope=None))
async def healthz() -> Liveness:
    """The process answers. No key, no details."""
    raise not_built()


@probes.get(
    "/readyz",
    response_model=Readiness,
    summary="Readiness",
    **route(scope=None, errors={503: ("not_ready",)}),
)
async def readyz() -> Readiness:
    """The database and the blob store answer. No key; a failure is 503 `not_ready` without saying
    which check failed."""
    raise not_built()


@router.get("/models", response_model=ModelsListResponse, summary="List models", tags=["models"], **route(scope=READ))
async def list_models() -> ModelsListResponse:
    """The models this deployment enables; the default is `default_model`."""
    raise not_built()


@router.get(
    "/admin/status",
    response_model=AdminStatusResponse,
    summary="Deployment status",
    tags=["admin"],
    **route(scope=OPERATOR),
)
async def admin_status() -> AdminStatusResponse:
    """Workers, job counts of every tenant, GPU and disk. The `operator` scope only: a tenant's
    `admin` key gets 403."""
    raise not_built()

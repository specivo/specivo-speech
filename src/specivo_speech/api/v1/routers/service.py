"""Health, readiness, models and the operator's status: the service around the jobs."""

from __future__ import annotations

from fastapi import APIRouter

from specivo_speech.api.blobs import Blobs
from specivo_speech.api.v1.routers._contract import OPERATOR, READ, route
from specivo_speech.api.v1.schemas.health import Liveness, Readiness
from specivo_speech.api.v1.schemas.service import AdminStatus, ModelList
from specivo_speech.api.v1.services import status
from specivo_speech.api.v1.settings import ApiSettings

# Outside /v1: probes of load balancers and orchestrators.
probes = APIRouter(tags=["health"])
router = APIRouter()


@probes.get("/healthz", response_model=Liveness, summary="Liveness", **route(scope=None))
async def healthz() -> Liveness:
    """The process answers. No key, no details."""
    return Liveness()


@probes.get(
    "/readyz",
    response_model=Readiness,
    summary="Readiness",
    **route(scope=None, errors={503: ("not_ready",)}),
)
async def readyz(store: Blobs) -> Readiness:
    """The database and the blob store answer. No key; a failure is 503 `not_ready` without saying
    which check failed."""
    await status.check_ready(store)
    return Readiness()


@router.get("/models", response_model=ModelList, summary="List models", tags=["models"], **route(scope=READ))
async def list_models(settings: ApiSettings) -> ModelList:
    """The models this deployment enables (`ENABLED_MODELS`, every model when unset); `default`
    marks the one a transcription runs when none is pinned."""
    return status.models(settings)


@router.get(
    "/admin/status",
    response_model=AdminStatus,
    summary="Deployment status",
    tags=["admin"],
    **route(scope=OPERATOR),
)
async def admin_status(settings: ApiSettings) -> AdminStatus:
    """Workers, job counts of every tenant, GPU and disk. The `operator` scope only: a tenant's
    `admin` key gets 403. The shape may change before the first release."""
    return await status.admin_status(settings)

"""Health, readiness, capabilities and models, and the operator's status: the service around the jobs."""

from __future__ import annotations

from fastapi import APIRouter

from specivo_speech.api.blobs import Blobs
from specivo_speech.api.v1.routers._contract import OPERATOR, READ, route
from specivo_speech.api.v1.schemas.health import Liveness, Readiness
from specivo_speech.api.v1.schemas.service import AdminStatus, Capabilities, ModelList
from specivo_speech.api.v1.services import capabilities, status
from specivo_speech.api.v1.settings import ApiSettings
from specivo_speech.store.engine import abegin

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


@router.get(
    "/capabilities",
    response_model=Capabilities,
    summary="What this deployment can run",
    tags=["models"],
    **route(scope=READ),
)
async def get_capabilities(settings: ApiSettings) -> Capabilities:
    """The models the running workers have installed, the pools, and the coverage table: for each language,
    which recognisers, aligners and language detection there are. A transcription is planned against
    exactly this, so a client can see before it submits that a language has no aligner here. Empty
    `models` while no inference worker is running."""
    return capabilities.capabilities(await _snapshot(settings), settings)


@router.get("/models", response_model=ModelList, summary="List models", tags=["models"], **route(scope=READ))
async def list_models(settings: ApiSettings) -> ModelList:
    """The `models` part of `GET /v1/capabilities`: the catalogue entries the running workers have
    installed, with devices, memory and licence."""
    return capabilities.models(await _snapshot(settings))


async def _snapshot(settings: ApiSettings) -> capabilities.Snapshot:
    async with abegin() as conn:
        return await conn.run_sync(capabilities.snapshot, capabilities.catalogue_of(settings))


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

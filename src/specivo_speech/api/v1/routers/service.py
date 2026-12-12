"""Health, readiness, capabilities and models, and the operator's status: the service around the jobs."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query
from fastapi.responses import Response

from specivo_speech.api.auth import Principal
from specivo_speech.api.blobs import Blobs
from specivo_speech.api.v1.routers._contract import OPERATOR, READ, route
from specivo_speech.api.v1.schemas.admin import AdminStatus, AuditLogPage, AuditLogQuery
from specivo_speech.api.v1.schemas.health import Liveness, Readiness
from specivo_speech.api.v1.schemas.service import Capabilities, ModelList
from specivo_speech.api.v1.security import Reader
from specivo_speech.api.v1.services import audit_log, capabilities, remote, status
from specivo_speech.api.v1.settings import ApiSettings
from specivo_speech.core import metrics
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


METRICS_ROUTE: dict = route(
    scope=OPERATOR,
    extra_responses={
        200: {
            "description": "The process's metrics in the Prometheus text format (version 0.0.4).",
            "content": {"text/plain": {"schema": {"type": "string"}}},
        }
    },
)


async def get_metrics() -> Response:
    """This process's metrics in the Prometheus text format: request counts and times, jobs
    submitted, rate-limit refusals, error codes. The `operator` scope only. Labels carry no
    id of a job, file or key and no content; the list of metrics is in the operator guide.
    The same text, without a key, on `METRICS_PORT` when it is set."""
    return Response(metrics.render(), media_type=metrics.CONTENT_TYPE)


probes.add_api_route(
    "/metrics",
    get_metrics,
    methods=["GET"],
    summary="Metrics",
    tags=["admin"],
    response_class=Response,
    **METRICS_ROUTE,
)


@router.get(
    "/capabilities",
    response_model=Capabilities,
    summary="What this deployment can run",
    tags=["models"],
    **route(scope=READ),
)
async def get_capabilities(principal: Reader, settings: ApiSettings) -> Capabilities:
    """The models the running workers have installed, the pools, and the coverage table: for each language,
    which recognisers, aligners and language detection there are. A transcription is planned against
    exactly this, so a client can see before it submits that a language has no aligner here. Empty
    `models` while no inference worker is running; a pool with `available: on_demand` keeps the models of
    its last worker. Remote models are listed only when the deployment, the tenant's vendor allow-list and
    this key allow their vendor and a credential exists (`features.remote_engines`; added in 0.4.0)."""
    return capabilities.capabilities(await _snapshot(settings, principal), settings)


@router.get("/models", response_model=ModelList, summary="List models", tags=["models"], **route(scope=READ))
async def list_models(principal: Reader, settings: ApiSettings) -> ModelList:
    """The `models` part of `GET /v1/capabilities`: the catalogue entries the running workers have
    installed, with devices, memory and licence."""
    return capabilities.models(await _snapshot(settings, principal))


async def _snapshot(settings: ApiSettings, principal: Principal) -> capabilities.Snapshot:
    async with abegin(principal.tenant) as conn:
        return await conn.run_sync(
            remote.snapshot_for, principal.tenant, settings, key_allowed=principal.remote_allowed
        )


@router.get(
    "/admin/status",
    response_model=AdminStatus,
    summary="Deployment status",
    tags=["admin"],
    **route(scope=OPERATOR, errors={503: ("not_ready",)}),
)
async def admin_status(settings: ApiSettings, store: Blobs) -> AdminStatus:
    """The release, database and blob store health, the open jobs of every tenant by worker pool
    (depth, running, expired leases), and the live workers with the models each has installed.
    The `operator` scope only: a tenant's `admin` key gets 403. A blob store that does not answer
    is reported as `unavailable`; a database that does not answer is 503 `not_ready`. The realtime
    workers are not listed: each one answers `GET /v1/recognize/status` itself (added in 0.3.0)."""
    return await status.admin_status(settings, store)


@router.get(
    "/admin/audit-log",
    response_model=AuditLogPage,
    summary="Read the audit log",
    tags=["admin"],
    **route(scope=OPERATOR, errors={400: (), 422: ()}, query=True),
)
async def admin_audit_log(query: Annotated[AuditLogQuery, Query()]) -> AuditLogPage:
    """Who changed what, newest first, over every tenant: key and tenant changes, webhook endpoint changes
    and automatic disabling, deletions through the API, purges, retention runs, throttled key lookups,
    migrations and grants. Entries hold ids and counts, never content. The `operator` scope only. Every read
    adds an `audit_log.read` entry. Entries are kept for the deployment's audit retention (365 days unless
    the operator changed it with `specivo-speech audit retention`). Added in 0.3.0."""
    return await audit_log.page(query)

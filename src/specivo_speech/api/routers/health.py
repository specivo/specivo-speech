"""Liveness for load balancers and container health checks.

``GET /health`` needs no key and answers ``{"status": "ok"}`` and nothing else, so an
unauthenticated caller learns only that the process is up. The service details are at
``GET /admin/status`` (operator scope, see ``routers/admin.py``).
"""

from fastapi import APIRouter

from specivo_speech.api.schemas import LivenessResponse

router = APIRouter(tags=["health"])


@router.get("/health", response_model=LivenessResponse)
async def health_check() -> LivenessResponse:
    """Liveness: the process answers. No key needed, no details."""
    return LivenessResponse()

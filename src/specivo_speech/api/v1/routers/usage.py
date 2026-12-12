"""``/v1/usage`` and ``/v1/quotas``: the tenant's usage sums, its limits and what counts against them."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from specivo_speech.api.v1.routers._contract import READ, route
from specivo_speech.api.v1.schemas.usage import Quotas, UsageList, UsageQuery
from specivo_speech.api.v1.security import Reader
from specivo_speech.api.v1.services import usage
from specivo_speech.api.v1.settings import ApiSettings

router = APIRouter(tags=["usage"])


@router.get(
    "/usage",
    response_model=UsageList,
    response_model_by_alias=True,
    summary="Usage sums",
    **route(scope=READ, errors={422: ()}, query=True),
)
async def get_usage(principal: Reader, query: Annotated[UsageQuery, Query()], settings: ApiSettings) -> UsageList:
    """Sums of the tenant's usage records in `[from, to)` (at most 400 days), grouped by `kind` (default),
    `model`, and a UTC `day` or `month`. A record is written for every finished job (`transcription`,
    `conversion`, `edit`: the audio of its result) and every answered `POST /v1/recognize` (`recognize`).
    Failed and cancelled jobs write none. No content, no file names. Records are kept for a number of
    months (`RETENTION_USAGE_MONTHS`): those from before `records_from` may already be deleted, and the sums of such a
    period may be incomplete or empty."""
    return await usage.usage_sums(principal.tenant, query, settings)


@router.get("/quotas", response_model=Quotas, summary="Limits and what is used", **route(scope=READ))
async def get_quotas(principal: Reader, settings: ApiSettings) -> Quotas:
    """The limits that apply to this tenant (its own quota or the deployment's default; null: no limit) and
    what counts against them now. Open jobs count with their probed audio, or the estimate from their input's
    size until it is probed."""
    return await usage.quota_view(principal.tenant, settings)

"""``/v1/deletion-receipts``: what a deletion removed. Added in 0.2.0."""

from __future__ import annotations

import uuid

from fastapi import APIRouter

from specivo_speech.api.v1.routers._contract import READ, route
from specivo_speech.api.v1.schemas.edits import DeletionReceipt
from specivo_speech.api.v1.security import Reader
from specivo_speech.api.v1.services import deletion_receipts
from specivo_speech.api.v1.settings import ApiSettings

router = APIRouter(prefix="/deletion-receipts", tags=["files"])

# The receipt of a 204 delete (documented on the delete routes).
RECEIPT_HEADER = {
    "Deletion-Receipt": {
        "description": "The id of the deletion's receipt (`GET /v1/deletion-receipts/{id}`); absent when "
        "nothing was live to delete. Added in 0.2.0.",
        "schema": {"type": "string", "format": "uuid"},
    }
}


@router.get(
    "/{receipt_id}",
    response_model=DeletionReceipt,
    summary="Get a deletion receipt",
    **route(scope=READ, errors={404: (), 422: ()}),
)
async def get_deletion_receipt(principal: Reader, settings: ApiSettings, receipt_id: uuid.UUID) -> DeletionReceipt:
    """A deletion: which files were marked deleted (the one asked for first, then those that held the
    same audio), which transcripts and job records went, why, who asked, how many stored contents were
    removed, and when. Every deletion writes one, by a request or by the housekeeper (expiry, a purge).
    Receipts are kept after the content is gone, until their own `expires_at`. Backups, copies a client
    downloaded, noncurrent versions in a versioned bucket, and blocks on the storage device are beyond
    them."""
    return await deletion_receipts.get(principal.tenant, receipt_id, settings.retention_receipt_days or None)

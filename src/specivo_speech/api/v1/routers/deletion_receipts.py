"""``/v1/deletion-receipts``: what a deletion removed. Added in 0.2.0."""

from __future__ import annotations

import uuid

from fastapi import APIRouter

from specivo_speech.api.v1.routers._contract import READ, route
from specivo_speech.api.v1.schemas.edits import DeletionReceipt
from specivo_speech.api.v1.security import Reader
from specivo_speech.api.v1.services import deletion_receipts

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
async def get_deletion_receipt(principal: Reader, receipt_id: uuid.UUID) -> DeletionReceipt:
    """A deletion of files: which were marked deleted (the one asked for first, then those that held the
    same audio), why, who asked, how many stored contents were removed, and when. Receipts are kept
    after the files are gone. Backups, copies a client downloaded, and blocks on the storage device are
    beyond them."""
    return await deletion_receipts.get(principal.tenant, receipt_id)

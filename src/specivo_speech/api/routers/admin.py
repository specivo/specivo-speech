from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo_speech.api.auth import require_admin
from specivo_speech.api.database import get_db
from specivo_speech.api.models import Setting, ShutdownRequest, ShutdownResponse
from specivo_speech.core.settings import Settings, get_settings

router = APIRouter(tags=["admin"], dependencies=[Depends(require_admin)])


@router.post("/admin/shutdown", response_model=ShutdownResponse)
async def request_shutdown(
    payload: ShutdownRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ShutdownResponse:
    """Request graceful shutdown of the daemon and VM.

    The daemon finishes the current file, then stops and shuts down the VM.
    Use cancel=true to cancel a pending shutdown request.

    With MACHINE_CONTROL_ENABLED=false (shared servers) the endpoint answers 404, as if
    it did not exist; it stays registered so the setting can change without a rebuild.
    """
    if not settings.machine_control_enabled:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Machine control is disabled on this deployment"
        )
    result = await db.execute(select(Setting).where(Setting.key == "daemon_status"))
    setting = result.scalar_one_or_none()
    current_status = setting.value if setting else "unknown"

    if payload.cancel:
        if current_status != "shutdown_requested":
            return ShutdownResponse(
                status=current_status,
                message="No pending shutdown to cancel.",
            )
        setting.value = "idle"
        await db.commit()
        return ShutdownResponse(
            status="idle",
            message="Shutdown cancelled. Daemon will continue processing.",
        )

    if current_status == "shutdown_requested":
        return ShutdownResponse(
            status="shutdown_requested",
            message="Shutdown already requested. Daemon will stop after current file.",
        )

    if current_status in ("stopped", "shutting_down"):
        return ShutdownResponse(
            status=current_status,
            message=f"Daemon is already {current_status}.",
        )

    # Set the shutdown request flag in the DB
    if setting:
        setting.value = "shutdown_requested"
    await db.commit()

    return ShutdownResponse(
        status="shutdown_requested",
        message="Shutdown requested. Daemon will finish the current file, then stop and shut down the VM.",
    )

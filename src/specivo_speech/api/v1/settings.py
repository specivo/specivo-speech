"""The settings as route dependencies (tests override ``get_settings``)."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from specivo_speech.core.settings import Settings, get_settings
from specivo_speech.core.settings_limits import RequestLimitSettings

ApiSettings = Annotated[Settings, Depends(get_settings)]


def request_limits(settings: ApiSettings) -> RequestLimitSettings:
    """What the key check reads. The realtime worker, which has no API settings, puts its own
    in place of this dependency (``realtime.main.create_app``)."""
    return settings


RequestLimits = Annotated[RequestLimitSettings, Depends(request_limits)]

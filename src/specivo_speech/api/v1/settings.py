"""The settings as a route dependency (tests override ``get_settings``)."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends

from specivo_speech.core.settings import Settings, get_settings

ApiSettings = Annotated[Settings, Depends(get_settings)]

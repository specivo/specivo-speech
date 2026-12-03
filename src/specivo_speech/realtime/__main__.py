"""Run the realtime recognize worker: ``specivo-speech realtime``.

One uvicorn worker process on purpose: the model is loaded once and recognitions are
serialised by the service's gate. Host and port from REALTIME_HOST / REALTIME_PORT;
behind a reverse proxy, ROOT_PATH, PROXY_HEADERS and FORWARDED_ALLOW_IPS as for the API.
"""

import logging
from collections.abc import Mapping
from typing import Any

import uvicorn

from specivo_speech.core.settings import RealtimeSettings, get_settings


def main(proxy_overrides: Mapping[str, Any] | None = None) -> None:
    """Start the worker. ``proxy_overrides``: the command's proxy flags (None: not given)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    get_settings().require_database_password()  # it reads API keys from the database
    settings = RealtimeSettings()
    uvicorn.run(
        "specivo_speech.realtime.main:app",
        host=settings.host,
        port=settings.port,
        workers=1,
        access_log=False,
        **settings.uvicorn_proxy_options(**(proxy_overrides or {})),
    )


if __name__ == "__main__":
    main()

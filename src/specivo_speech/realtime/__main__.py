"""Run the realtime recognize worker: ``specivo-speech realtime``.

One uvicorn worker process on purpose: the model is loaded once and recognitions are
serialised by the service's gate. Host and port from REALTIME_HOST / REALTIME_PORT;
behind a reverse proxy, ROOT_PATH, PROXY_HEADERS and FORWARDED_ALLOW_IPS as for the API.
The models directory (``MODELS_DIR``) is checked and every library cache pointed at it
before the app (and with it any ML library) is imported.
"""

import logging
import sys
from collections.abc import Mapping
from typing import Any

import uvicorn

from specivo_speech.core import logs, models_dir
from specivo_speech.core.error_text import safe_error
from specivo_speech.core.server_logs import uvicorn_log_config
from specivo_speech.core.settings import RealtimeSettings, get_settings

# Connections at once; beyond, uvicorn answers 503 without reading the request.
LIMIT_CONCURRENCY = 64


def main(proxy_overrides: Mapping[str, Any] | None = None) -> None:
    """Start the worker. ``proxy_overrides``: the command's proxy flags (None: not given)."""
    settings = RealtimeSettings()
    logs.configure("realtime", settings)  # the rest of it (metrics, tracing) with the app
    get_settings().require_database_password()  # it reads API keys from the database
    _harden(settings)
    models_dir.prepare()  # ModelsDirError: the command prints the fix and exits 2
    uvicorn.run(
        "specivo_speech.realtime.main:app",
        host=settings.host,
        port=settings.port,
        workers=1,
        access_log=False,
        log_config=uvicorn_log_config(settings),
        limit_concurrency=LIMIT_CONCURRENCY,
        **settings.uvicorn_proxy_options(**(proxy_overrides or {})),
    )


def _harden(settings: RealtimeSettings) -> None:
    """Non-dumpable process; the decode tools' sandbox checked against the kernel (in
    this process: uvicorn runs the app here, one worker, no reload)."""
    from specivo_speech.media import sandbox

    sandbox.harden_process()
    try:
        sandbox.check(settings.media_sandbox)
    except sandbox.SandboxUnavailable as exc:
        logging.getLogger("realtime").error("%s", safe_error(exc))
        sys.exit(1)


if __name__ == "__main__":
    main()

"""Run the realtime recognize worker: ``specivo-speech realtime``.

One uvicorn worker process on purpose: the model is loaded once and recognitions are
serialised by the service's gate. Host and port from REALTIME_HOST / REALTIME_PORT.
"""

import logging

import uvicorn

from specivo_speech.core.settings import RealtimeSettings, get_settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    get_settings().require_database_password()  # it reads API keys from the database
    settings = RealtimeSettings()
    uvicorn.run("specivo_speech.realtime.main:app", host=settings.host, port=settings.port, workers=1, access_log=False)


if __name__ == "__main__":
    main()

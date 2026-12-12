"""uvicorn's log lines (``core.server_logs``): JSON with ``LOG_FORMAT=json``, its own format
otherwise, and in both without query strings and exception messages."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest

# A process of its own: uvicorn's and our logging configuration are global.
_SERVER = """
import asyncio, logging, sys
import uvicorn
from specivo_speech.api.v1 import http
from specivo_speech.core import logs
from specivo_speech.core.server_logs import uvicorn_log_config
from specivo_speech.core.settings_observability import ObservabilitySettings

settings = ObservabilitySettings(LOG_FORMAT=sys.argv[1])
logs.configure("api", settings)
app = http.SpeechAPI()
http.install(app)

@app.get("/fine")
def fine(): return {}

async def main():
    config = uvicorn.Config(app, port=0, access_log=True, log_config=uvicorn_log_config(settings), ws="none")
    server = uvicorn.Server(config)
    running = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    request = ["GET /fine?client_ref=marker HTTP/1.1", "Host: x", "X-Request-Id: req-7", "Connection: close", "", ""]
    writer.write("\\r\\n".join(request).encode())
    await reader.read()
    writer.close()
    error = logging.getLogger("uvicorn.error")
    error.info('%s - "WebSocket %s" 403', "192.0.2.7:5000", "/v1/live?client_ref=marker")
    try:
        raise RuntimeError("mark" + "er words")  # a traceback shows this source line
    except RuntimeError:
        error.exception("Exception in ASGI application\\n")
    server.should_exit = True
    await running

asyncio.run(main())
"""


def _lines(log_format: str) -> list[str]:
    done = subprocess.run(
        [sys.executable, "-c", _SERVER, log_format], capture_output=True, text=True, timeout=60, check=False
    )
    assert done.returncode == 0, done.stderr
    return [line for line in (done.stdout + done.stderr).splitlines() if line.strip()]


def test_with_json_every_line_is_an_object_with_our_fields() -> None:
    events = [json.loads(line) for line in _lines("json")]
    assert all({"time", "level", "logger", "process", "message"} <= event.keys() for event in events)
    assert {event["process"] for event in events} == {"api"}
    (access,) = [e for e in events if e["logger"] == "uvicorn.access"]
    assert '"GET /fine HTTP/1.1" 200' in access["message"]
    assert access["request_id"] == "req-7"
    messages = [e["message"] for e in events if e["logger"] == "uvicorn.error"]
    assert any(m.startswith("Started server process") for m in messages)
    assert any('"WebSocket /v1/live" 403' in m for m in messages)
    (failed,) = [e for e in events if e.get("exc_type")]
    assert failed["exc_type"] == "RuntimeError" and "Traceback" not in failed["message"]
    assert "marker" not in json.dumps(events)


def test_with_text_uvicorn_keeps_its_format() -> None:
    lines = _lines("text")
    assert any(line.startswith("INFO:     Started server process") for line in lines)
    assert any(line.startswith("INFO:") and '"GET /fine HTTP/1.1" 200 OK' in line for line in lines)
    assert any("builtins.RuntimeError" in line for line in lines)
    assert "marker" not in "\n".join(lines)


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_reload_keeps_uvicorns_own_handlers(log_format: Any) -> None:
    from specivo_speech.core.server_logs import uvicorn_log_config
    from specivo_speech.core.settings_observability import ObservabilitySettings

    config = uvicorn_log_config(ObservabilitySettings(LOG_FORMAT=log_format), reload=True)
    assert config["loggers"]["uvicorn"]["handlers"] == ["default"]

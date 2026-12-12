"""uvicorn's log lines (``core.server_logs``): JSON with ``LOG_FORMAT=json``, its own format
otherwise, and in both without query strings and exception messages."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from typing import Any

import pytest

from specivo_speech.core import logs
from specivo_speech.core.server_logs import uvicorn_log_config
from specivo_speech.core.settings_observability import ObservabilitySettings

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

UPGRADE = ["Upgrade: websocket", "Connection: Upgrade", "Sec-WebSocket-Version: 13",
           "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ=="]
REQUESTS = [
    ["GET /fine?a=marker HTTP/1.1", "X-Request-Id: req-7", "Connection: close"],
    ["OPTIONS *?a=marker HTTP/1.1", "Connection: close"],
    ["GET http://x/fine?a=marker HTTP/1.1", "Connection: close"],
    ["GET /nows?a=marker HTTP/1.1", *UPGRADE],
    ["GET http://x/nows?a=marker HTTP/1.1", *UPGRADE],
]

async def ask(port, lines):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write("\\r\\n".join([*lines, "Host: x", "", ""]).encode())
    answer = await asyncio.wait_for(reader.readline(), 10)
    writer.close()
    print("answered", answer.decode().strip(), file=sys.__stdout__)

async def main():
    config = uvicorn.Config(app, port=0, access_log=True, log_config=uvicorn_log_config(settings), http=sys.argv[2])
    server = uvicorn.Server(config)
    running = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    for lines in REQUESTS:
        await ask(server.servers[0].sockets[0].getsockname()[1], lines)
    try:
        raise RuntimeError("mark" + "er words")  # a traceback shows this source line
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application\\n")
    server.should_exit = True
    await running

asyncio.run(main())
"""
IMPLEMENTATIONS = ["httptools", "h11"]


def _run(code: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True, timeout=60, check=False)


def _lines(log_format: str, implementation: str) -> list[str]:
    done = _run(_SERVER, log_format, implementation)
    assert done.returncode == 0, done.stderr
    lines = [line for line in (done.stdout + done.stderr).splitlines() if line.strip()]
    answers = [line for line in lines if line.startswith("answered ")]
    assert len(answers) == 5 and sum("403" in line for line in answers) == 2, answers
    return [line for line in lines if line not in answers]


@pytest.mark.parametrize("implementation", IMPLEMENTATIONS)
def test_with_json_every_line_is_an_object_with_our_fields(implementation: str) -> None:
    events = [json.loads(line) for line in _lines("json", implementation)]
    assert all({"time", "level", "logger", "process", "message"} <= event.keys() for event in events)
    assert {event["process"] for event in events} == {"api"}
    access = [e for e in events if e["logger"] == "uvicorn.access"]
    assert len(access) == 3
    assert '"GET /fine HTTP/1.1" 200' in access[0]["message"] and access[0]["request_id"] == "req-7"
    assert '"OPTIONS %2A HTTP/1.1"' in access[1]["message"]  # the target ``*``, quoted by uvicorn
    messages = [e["message"] for e in events if e["logger"] == "uvicorn.error"]
    assert any(m.startswith("Started server process") for m in messages)
    assert sum('/nows" 403' in m for m in messages) == 2
    (failed,) = [e for e in events if e.get("exc_type")]
    assert failed["exc_type"] == "RuntimeError" and "Traceback" not in failed["message"]
    assert "marker" not in json.dumps(events)


@pytest.mark.parametrize("implementation", IMPLEMENTATIONS)
def test_with_text_uvicorn_keeps_its_format(implementation: str) -> None:
    lines = _lines("text", implementation)
    assert any(line.startswith("INFO:     Started server process") for line in lines)
    assert any(line.startswith("INFO:") and '"GET /fine HTTP/1.1" 200 OK' in line for line in lines)
    assert any("builtins.RuntimeError" in line for line in lines)
    assert "marker" not in "\n".join(lines)


# A lifespan that fails at the start or at the end, with a message of ours and one that is not.
_LIFESPAN = """
import asyncio, contextlib, sys
import uvicorn
from specivo_speech.api.v1 import http
from specivo_speech.core import logs
from specivo_speech.core.errors import ScratchFull
from specivo_speech.core.server_logs import uvicorn_log_config
from specivo_speech.core.settings_observability import ObservabilitySettings

settings = ObservabilitySettings(LOG_FORMAT=sys.argv[1])
logs.configure("api", settings)

def fail():
    try:
        raise RuntimeError("mark" + "er words")
    except RuntimeError as exc:
        raise ScratchFull("our own words") from exc

@contextlib.asynccontextmanager
async def lifespan(app):
    if sys.argv[2] == "start":
        fail()
    asyncio.get_running_loop().call_later(0.3, setattr, server, "should_exit", True)
    yield
    fail()

config = uvicorn.Config(http.SpeechAPI(lifespan=lifespan), port=0, log_config=uvicorn_log_config(settings))
server = uvicorn.Server(config)
server.run()
"""


@pytest.mark.parametrize("when", ["start", "stop"])
@pytest.mark.parametrize("log_format", ["json", "text"])
def test_a_failed_start_or_stop_is_logged_without_messages(log_format: str, when: str) -> None:
    done = _run(_LIFESPAN, log_format, when)
    lines = done.stdout + done.stderr
    assert "marker" not in lines
    assert "ScratchFull: our own words" in lines and "builtins.RuntimeError" in lines
    assert ("startup failed" if when == "start" else "shutdown failed") in lines
    if log_format == "json":
        assert all(json.loads(line) for line in lines.splitlines())


# What nothing catches: an asyncio task, a callback, a thread, the main thread.
_UNCAUGHT = """
import asyncio, gc, logging, sys, threading
from specivo_speech.core import logs
from specivo_speech.core.settings_observability import ObservabilitySettings

logs.configure("daemon", ObservabilitySettings(LOG_FORMAT=sys.argv[1], LOG_LEVEL="DEBUG"))
SECRET = "mark" + "er"

def broken(*args): raise RuntimeError(SECRET)

async def task(): broken()

async def main():
    lost = asyncio.create_task(task())
    asyncio.get_running_loop().call_soon(broken, SECRET)
    await asyncio.sleep(0.05)
    del lost
    gc.collect()

asyncio.run(main())
thread = threading.Thread(target=broken, name="sweeper")
thread.start()
thread.join()
logging.getLogger("botocore.auth").debug("https://bucket/%s", SECRET)
broken()
"""


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_what_nothing_catches_is_logged_without_its_message(log_format: str) -> None:
    done = _run(_UNCAUGHT, log_format)
    assert done.returncode == 1 and done.stdout == ""
    assert "marker" not in done.stderr
    for said in (
        "Task exception was never retrieved",
        "Exception in callback broken",
        "thread sweeper ends",
        "Uncaught exception: the process ends",
    ):
        assert said in done.stderr, said
    if log_format == "json":
        events = [json.loads(line) for line in done.stderr.splitlines()]
        assert sum(event.get("exc_type") == "RuntimeError" for event in events) == 4


@pytest.mark.parametrize(("level", "kept"), [("DEBUG", logging.INFO), ("ERROR", logging.ERROR)])
def test_the_storage_libraries_never_log_at_debug(level: Any, kept: int) -> None:
    root = logging.getLogger()
    before, handlers = root.level, list(root.handlers)
    names = ("boto3", "botocore", "s3transfer", "urllib3")
    levels = {name: logging.getLogger(name).level for name in names}
    try:
        logs.configure("api", ObservabilitySettings(LOG_LEVEL=level))
        assert {logging.getLogger(name).getEffectiveLevel() for name in names} == {kept}
    finally:
        root.setLevel(before)
        root.handlers[:] = handlers
        for name, was in levels.items():
            logging.getLogger(name).setLevel(was)


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_reload_keeps_uvicorns_own_handlers(log_format: Any) -> None:
    config = uvicorn_log_config(ObservabilitySettings(LOG_FORMAT=log_format), reload=True)
    assert config["loggers"]["uvicorn"]["handlers"] == ["default"]

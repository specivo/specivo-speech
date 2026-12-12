"""A local HTTP server for tests: records every request (a webhook POST or a fetch GET),
answers from a script."""

from __future__ import annotations

import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


@dataclass
class Received:
    path: str
    headers: dict[str, str]
    body: bytes


@dataclass
class Reply:
    status: int = 200
    body: bytes = b"ok"
    headers: dict[str, str] = field(default_factory=dict)
    delay_secs: float = 0.0  # before the status line
    drip_secs: float = 0.0  # between bytes of the body
    length: bool = True  # send Content-Length (else the body ends when the connection closes)


@dataclass
class Receiver:
    port: int
    received: list[Received] = field(default_factory=list)
    script: list[Reply] = field(default_factory=list)  # one per request; then 200

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/hooks/speech"

    def next_reply(self) -> Reply:
        return self.script.pop(0) if self.script else Reply()


def _handler(receiver: Receiver) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 (the name http.server calls)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length)
            receiver.received.append(Received(self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            self._answer(receiver.next_reply())

        def do_GET(self) -> None:  # noqa: N802 (the name http.server calls)
            receiver.received.append(Received(self.path, {k.lower(): v for k, v in self.headers.items()}, b""))
            self._answer(receiver.next_reply())

        def _answer(self, reply: Reply) -> None:
            time.sleep(reply.delay_secs)
            try:
                self.send_response(reply.status)
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                if reply.length:
                    self.send_header("Content-Length", str(len(reply.body)))
                self.end_headers()
                self._write(reply)
            except OSError:  # the client hung up (a test of its deadline)
                pass

        def _write(self, reply: Reply) -> None:
            if not reply.drip_secs:
                self.wfile.write(reply.body)
                return
            for i in range(len(reply.body)):
                self.wfile.write(reply.body[i : i + 1])
                self.wfile.flush()
                time.sleep(reply.drip_secs)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    return Handler


@contextmanager
def running_receiver() -> Generator[Receiver]:
    receiver = Receiver(port=0)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(receiver))
    server.daemon_threads = True
    receiver.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield receiver
    finally:
        server.shutdown()
        server.server_close()

"""The batch daemon with a model host whose adapters only wait: for tests that run it as a process.

``python -m tests.fake_daemon`` runs ``specivo_speech.workers.daemon_main`` unchanged,
with ``FAKE_TRANSCRIBE_SECS`` (default 1) as the time one recognition takes.
Everything else (settings, schema check, claims, heartbeat, signals, sweeps, wake-ups,
the media pool's real ffmpeg work) is the real daemon.
"""

from __future__ import annotations

import os
from typing import Any

from specivo_speech.engines import host
from tests.fake_host import FakeHost


def _waiting_host(**_: Any) -> FakeHost:
    secs = float(os.environ.get("FAKE_TRANSCRIBE_SECS", "1"))
    return FakeHost(expect_bytes=None, transcribe_secs=secs)


def main() -> None:
    host.ModelHost = _waiting_host  # ty: ignore[invalid-assignment]
    from specivo_speech.workers import daemon_main

    daemon_main.main()


if __name__ == "__main__":
    main()

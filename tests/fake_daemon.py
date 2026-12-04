"""The batch daemon with a model manager that only waits: for tests that run it as a process.

``python -m tests.fake_daemon`` runs ``specivo_speech.workers.daemon_main`` unchanged,
with ``FAKE_TRANSCRIBE_SECS`` (default 1) as the time one transcription takes and no
ffprobe. Everything else (settings, schema check, claims, heartbeat, signals, sweeps,
wake-ups) is the real daemon.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from specivo_speech.engines import model_manager
from specivo_speech.media import probe
from specivo_speech.registry import model_registry as reg


class WaitingManager:
    def __init__(self, **_: Any) -> None:
        self._device, self._compute_type = "cpu", "int8"
        self.loaded: str | None = None

    def ensure(self, model_id: str) -> reg.ModelSpec:
        spec = reg.get(model_id)
        assert spec is not None
        self.loaded = model_id
        return spec

    def transcribe(self, model_id: str, filepath: Path, language: str, diarize_method: str) -> dict:
        time.sleep(float(os.environ.get("FAKE_TRANSCRIBE_SECS", "1")))
        segment = {"start": 0.0, "end": 1.5, "text": " Good morning."}
        return {
            "result": {"segments": [segment]},
            "detected_language": "en",
            "model_name": model_id,
            "duration_secs": 1.5,
        }

    def current_id(self) -> str | None:
        return self.loaded

    def release(self) -> None:
        self.loaded = None


def main() -> None:
    model_manager.ModelManager = WaitingManager  # ty: ignore[invalid-assignment]
    probe.duration_seconds = lambda path: 1.5  # ty: ignore[invalid-assignment]
    from specivo_speech.workers import daemon_main

    daemon_main.main()


if __name__ == "__main__":
    main()

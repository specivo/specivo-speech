"""The local profile with a model pool whose adapters only wait: for tests that run it as a process.

``python -m tests.fake_local`` runs ``specivo-speech local`` unchanged, with
``FAKE_TRANSCRIBE_SECS`` (default 0) as the time one batch recognition takes. Recognize calls
answer at once.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from specivo_speech.engines import pool
from tests.fake_host import FakeHost, FakeRecognizer


class _Recognizer(FakeRecognizer):
    def transcribe_pcm(self, pcm: Any, language: str | None) -> tuple[str, str]:
        return "Good afternoon.", language or "en"


class _Host(FakeHost):
    def __init__(self, **_: Any) -> None:
        super().__init__(expect_bytes=None, transcribe_secs=float(os.environ.get("FAKE_TRANSCRIBE_SECS", "0")))
        self._adapters["recognizer"] = _Recognizer(self)

    def load_warm(self) -> None:
        self.load("recognizer", "whisper-small")

    @contextmanager
    def using(self, kind: str, model_id: str) -> Generator[Any]:
        yield self.adapter(kind, model_id)


def main() -> int:
    pool.ModelPool = _Host  # ty: ignore[invalid-assignment]
    from specivo_speech.cli.main import main as command

    return command(["local", *sys.argv[1:]])


if __name__ == "__main__":
    sys.exit(main())

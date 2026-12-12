"""Turns at a loaded model that two threads use: the batch job and a recognize call (the local
profile runs both in one process, with one model pool).

The recognisers hold their ``FairLock`` around each single call of the model, so a recognize
call waits for at most the batch in progress, not for the rest of the file. A plain lock
would not do: the batch thread releases it and takes it again before the other one wakes.
"""

from __future__ import annotations

import threading
from collections import deque


class FairLock:
    """A lock given in the order it was asked for. Not reentrant."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._taken = False
        self._waiting: deque[threading.Event] = deque()

    def __enter__(self) -> None:
        with self._guard:
            if not self._taken:
                self._taken = True
                return
            turn = threading.Event()
            self._waiting.append(turn)
        turn.wait()  # handed over still taken

    def __exit__(self, *_exc: object) -> None:
        with self._guard:
            if self._waiting:
                self._waiting.popleft().set()
            else:
                self._taken = False

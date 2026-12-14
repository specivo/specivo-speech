"""A clock for the keep-warm loops that moves only when a test moves it.

A keep-warm loop sleeps until its model was idle for an interval. On the real clock a test
would count the rounds that fit into a window, and a slow machine fits fewer. Here the test
moves the time, and each step ends once every loop sleeps again: the rounds are exact.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

# Real seconds a round may take before the test gives up on the loop: a guard, not a wait.
STUCK_SECS = 30


class FakeClock:
    """``monotonic()`` and ``sleep()`` of the realtime modules; ``loops`` loops sleep on it."""

    def __init__(self, loops: int = 1) -> None:
        self.now = 1000.0
        self.loops = loops
        self._asleep: list[tuple[float, asyncio.Future[None]]] = []
        self._fell_asleep = asyncio.Event()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from specivo_speech.realtime import pinned, service

        sleeping = SimpleNamespace(**{**vars(asyncio), "sleep": self.sleep})
        monkeypatch.setattr(service, "asyncio", sleeping)
        monkeypatch.setattr(pinned, "asyncio", sleeping)
        monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: self.now))

    async def sleep(self, secs: float) -> None:
        sleeper = (self.now + secs, asyncio.get_running_loop().create_future())
        self._asleep.append(sleeper)
        self._fell_asleep.set()
        try:
            await sleeper[1]
        finally:
            if sleeper in self._asleep:  # cancelled
                self._asleep.remove(sleeper)

    async def advance(self, secs: float) -> None:
        """Move the time by ``secs``, waking each loop when its sleep ends; returns when all
        loops sleep again."""
        end = self.now + secs
        await self._all_asleep()
        while (sleeper := min(self._asleep, key=lambda s: s[0]))[0] <= end:
            self._asleep.remove(sleeper)
            self.now = sleeper[0]
            sleeper[1].set_result(None)
            await self._all_asleep()
        self.now = end

    async def _all_asleep(self) -> None:
        async with asyncio.timeout(STUCK_SECS):
            while len(self._asleep) < self.loops:
                self._fell_asleep.clear()
                await self._fell_asleep.wait()

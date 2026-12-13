"""The workers of the local profile, as threads: an inference worker, a media worker and the
housekeeper. Each has its own row in ``workers`` and runs the loops its process runs on a
server; the media worker is apart so a conversion does not wait for a transcription.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from specivo_speech.core import pools
from specivo_speech.core.settings import DaemonSettings, HousekeeperSettings
from specivo_speech.housekeeper import main as housekeeper
from specivo_speech.queue.config import QueueConfig
from specivo_speech.workers import daemon_main

log = logging.getLogger("local")

# Beyond the workers' own grace periods, how long a stop waits for a thread.
_JOIN_SLACK_SECS = 30.0


@dataclass
class Workers:
    """The worker threads: ``start`` them, ``join`` them once ``stop`` is set. One that ends
    before that sets ``stop`` and calls ``on_failure``: the process must not go on without it."""

    settings: DaemonSettings
    housekeeper: HousekeeperSettings
    config: QueueConfig  # of both pools
    manager: Any
    encoders: frozenset[str] | None
    stop: threading.Event
    hurry: threading.Event
    on_failure: Callable[[], None]
    failed: bool = False
    # A job's thread, or a worker's, was left running: the process has to end by ``os._exit``.
    abandoned: bool = False
    _members: list[daemon_main.Registered] = field(default_factory=list)
    _threads: list[threading.Thread] = field(default_factory=list)

    def start(self) -> None:
        """Register the workers (the API then knows the models they can load) and run them."""
        for pool in (pools.INFERENCE, pools.MEDIA):
            config = replace(self.config, pools=(pool,))
            manager = self.manager if pool == pools.INFERENCE else None
            encoders = self.encoders if pool == pools.MEDIA else None
            worker_id = daemon_main.register(config, self.settings, manager, encoders)
            member = daemon_main.Registered(worker_id, config, manager, encoders)
            self._members.append(member)
            self._run(pool, lambda member=member: self._work(member))
        self._run("housekeeper", lambda: housekeeper.serve(self.housekeeper, self.stop))

    def _work(self, member: daemon_main.Registered) -> None:
        # The local profile never exits idle (settings_local), so the exit code is not used here.
        abandoned, _ = daemon_main.serve(self.settings, member, self.stop, self.hurry)
        if abandoned:
            self.abandoned = True

    def _run(self, name: str, loops: Callable[[], None]) -> None:
        def run() -> None:
            try:
                loops()
            except Exception:
                log.exception("The %s thread failed", name)
            if not self.stop.is_set():
                self.failed = True
                self.stop.set()
                self.on_failure()

        thread = threading.Thread(target=run, name=f"local-{name}", daemon=True)
        self._threads.append(thread)
        thread.start()

    def join(self) -> None:
        """Wait for the threads to end, then mark their workers stopped."""
        for thread in self._threads:
            thread.join(self.config.shutdown_grace_secs + self.config.finish_grace_secs + _JOIN_SLACK_SECS)
            if thread.is_alive():
                log.warning("%s is still running; leaving it", thread.name)
                self.abandoned = True
        for member in self._members:
            daemon_main.mark_stopped(member.worker_id)

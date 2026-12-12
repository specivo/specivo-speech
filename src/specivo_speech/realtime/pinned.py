"""The models a realtime worker pins: loaded at start, warm, each behind its own gate.

``REALTIME_MODELS`` names them (catalogue ids with the capability ``recognize``; the first
is the default). They are loaded through the model pool as warm models (``engines.pool``:
never unloaded, checked together against ``REALTIME_MEMORY_BUDGET_MB`` /
``REALTIME_GPU_MEMORY_BUDGET_MB``, loaded only from ``MODELS_DIR``), then each is warmed up
by its ``RecognizeService``, which keeps the gate, the waiting limit, the windowing and the
keep-warm of one model. The worker is ready only when every pinned model is.

With ``REALTIME_SHARED_GATE`` the pinned models share the first one's gate: one recognition
runs at a time on the worker, the waiting room (``RECOGNIZE_MAX_WAITING``) is one for all of
them, and its tenants' shares and turns count over every model. Keep-warm is unchanged: it
takes the gate only when it is free and nobody waits, so with a shared gate it never runs
while any model recognises; a request for any model arriving during a keep-warm round waits
for it (one short inference), as it does for its own model's round without a shared gate.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from specivo_speech.core.error_text import safe_error
from specivo_speech.core.settings import RealtimeSettings, load_engine_settings
from specivo_speech.realtime import routing
from specivo_speech.realtime.service import Recognizer, RecognizeService, model_entry, recognize_capable
from specivo_speech.registry.catalogue import ModelEntry

if TYPE_CHECKING:
    from specivo_speech.engines.pool import ModelPool

log = logging.getLogger("realtime.pinned")


class PinnedModels:
    def __init__(
        self,
        services: Sequence[RecognizeService],
        entries: Sequence[ModelEntry],
        prepare: Callable[[], None] | None = None,
        device: str = "cpu",
        shared_gate: bool = False,
    ) -> None:
        if not services or len(services) != len(entries):
            raise ValueError("one service per pinned model, at least one")
        self.entries = list(entries)
        self.services = {e.id: s for e, s in zip(entries, services, strict=True)}
        for service in services:
            service.peers = [s for s in services if s is not service]
            service.keep_warm_decode_lock = services[0].keep_warm_decode_lock
            if shared_gate:
                service.gate = services[0].gate
        self.shared_gate = shared_gate
        self.device = device
        self._prepare = prepare
        self._load_error: str | None = None

    @classmethod
    def of(cls, service: RecognizeService) -> PinnedModels:
        """One model behind an existing service (tests, and a worker built by hand)."""
        return cls([service], [model_entry(service.recognizer.model_id)])

    # -- state ----------------------------------------------------------------

    @property
    def ids(self) -> list[str]:
        return [e.id for e in self.entries]

    @property
    def ready(self) -> bool:
        """Every pinned model is loaded and warmed up."""
        return all(s.ready for s in self.services.values())

    @property
    def prepare_error(self) -> str | None:
        """Why loading the pinned models through the pool failed (every model stays not
        ready); None when it did not."""
        return self._load_error

    @property
    def load_error(self) -> str | None:
        return self._load_error or next((s.load_error for s in self.services.values() if s.load_error), None)

    @property
    def waiting(self) -> int:
        """Requests waiting for a gate, over every pinned model."""
        return sum(s.waiting for s in self.services.values())

    @property
    def idle_secs(self) -> float:
        """Seconds since the most recently used pinned model last finished a recognition."""
        return min(s.idle_secs for s in self.services.values())

    # -- start ----------------------------------------------------------------

    def load_and_warm_up(self) -> None:
        """Load the pinned models (the pool's warm models), then warm each one up. A
        failure is kept in ``load_error`` and the worker stays not ready."""
        if self._prepare is not None:
            try:
                self._prepare()
            except Exception as exc:
                # The whole message, unlike a log line: only a key with the `operator` scope reads
                # it (``realtime.status``), and it is set at the start, before any client's input.
                # The pool names the daemon's setting; on this worker it is REALTIME_MODELS
                message = str(exc).replace("WARM_MODELS:", "REALTIME_MODELS:")
                self._load_error = f"{type(exc).__name__}: {message}"
                why = safe_error(exc).replace("WARM_MODELS:", "REALTIME_MODELS:")
                log.error("Pinned models failed to load: %s", why, exc_info=exc)
                return
        for service in self.services.values():
            service.load_and_warm_up()
            if not service.ready:
                return  # logged by the service; the rest would not make the worker ready
        log.info("Ready: %s", ", ".join(self.ids))

    def keep_warm(self, interval_secs: float, decode_slots: asyncio.Semaphore | None = None) -> asyncio.Future:
        """Each pinned model's keep-warm task (see ``RecognizeService.keep_warm``), started
        now and staggered by ``interval_secs / n`` so two idle models never warm at once;
        cancel the future to stop them all."""
        step = interval_secs / len(self.services)
        return asyncio.gather(
            *(_after(i * step, s, interval_secs, decode_slots) for i, s in enumerate(self.services.values()))
        )

    # -- requests -------------------------------------------------------------

    def route(self, model: str | None, language: str | None) -> tuple[RecognizeService, ModelEntry, str | None]:
        """The service, catalogue entry and language of a request (``ApiError`` when refused).

        A catalogue model this worker could pin but does not is 409 ``model_not_loaded``."""
        chosen = routing.choose(self.entries, model, language, recognize_capable)
        entry = next(e for e in self.entries if e.id == chosen.model_id)
        return self.services[chosen.model_id], entry, chosen.language


async def _after(
    delay_secs: float, service: RecognizeService, interval_secs: float, decode_slots: asyncio.Semaphore | None
) -> None:
    """``service.keep_warm`` after ``delay_secs`` (created only then: nothing left un-awaited
    when the worker stops first)."""
    if delay_secs > 0:
        await asyncio.sleep(delay_secs)
    await service.keep_warm(interval_secs, decode_slots)


def build(cfg: RealtimeSettings) -> PinnedModels:
    """The pinned models of ``cfg`` (not loaded yet). ``ValueError`` for an unknown model, one
    without the capability ``recognize``, or one whose adapter has no in-memory path."""
    from specivo_speech.engines.pool import Budget, ModelPool
    from specivo_speech.engines.threads import apply_torch_threads
    from specivo_speech.realtime.recognizers import PooledRecognizer
    from specivo_speech.registry import catalogue

    ids = cfg.pinned_model_ids()
    entries = [model_entry(model_id) for model_id in ids]
    engine = load_engine_settings()
    apply_torch_threads(engine.torch_num_threads)  # before any model loads
    # 0 on the host: no check (the container's limit is the operator's sizing)
    budget = Budget.from_settings(
        cfg.memory_budget_mb, cfg.gpu_memory_budget_mb, limit=None, setting="REALTIME_MEMORY_BUDGET_MB"
    )
    pool = ModelPool(
        device=cfg.device,
        compute_type=cfg.compute_type,
        catalogue=catalogue.cached(engine.models_overlay_dir),
        models_dir=engine.models_dir,
        budget=budget,
        warm=ids,
        whisper_batch_size=1,  # a window at a time
    )
    services = [_service(PooledRecognizer(pool, entry), cfg) for entry in entries]
    return PinnedModels(services, entries, prepare=pool.load_warm, device=cfg.device, shared_gate=cfg.shared_gate)


def _service(recognizer: Recognizer, cfg: RealtimeSettings) -> RecognizeService:
    return RecognizeService(recognizer, cfg.max_waiting, cfg.wait_secs, cfg.max_seconds, cfg.window_secs)


def build_shared(cfg: RealtimeSettings, pool: ModelPool) -> PinnedModels | None:
    """Recognize on the model pool of the batch worker in the same process (the local
    profile). ``REALTIME_MODELS`` names the models as on a realtime worker: they are among the
    pool's warm models, and the caller warms them up (``load_and_warm_up``). Without it every
    installed model that can recognize is offered at once and loads with its first call; None
    when there is none."""
    from specivo_speech.realtime.recognizers import CONVERTERS, SharedRecognizer

    if cfg.names_models:
        entries = [model_entry(model_id) for model_id in cfg.pinned_model_ids()]
    else:
        entries = [e for e in pool.loadable_entries() if e.adapter in CONVERTERS and recognize_capable(e.id)]
    if not entries:
        return None
    services = [_service(SharedRecognizer(pool, entry), cfg) for entry in entries]
    if not cfg.names_models:
        for service in services:
            service.mark_ready()
    return PinnedModels(services, entries, device=pool.device, shared_gate=cfg.shared_gate)

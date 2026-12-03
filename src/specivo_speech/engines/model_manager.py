"""Swap-on-demand model loading: hold one engine at a time, reload on change."""

from __future__ import annotations

import logging
from pathlib import Path

from specivo_speech.engines import Engine, engine_for
from specivo_speech.engines.base import trim_process_memory
from specivo_speech.registry import model_registry as reg

log = logging.getLogger("daemon.model_manager")


class ModelManager:
    def __init__(
        self,
        device: str,
        compute_type: str,
        hf_token: str | None,
        diarize_device: str | None = None,
        engine_factory=engine_for,
    ) -> None:
        self._device = device
        self._compute_type = compute_type
        self._hf_token = hf_token
        self._diarize_device = diarize_device
        self._engine_factory = engine_factory
        self._engine: Engine | None = None
        self._current_id: str | None = None

    def current_id(self) -> str | None:
        return self._current_id

    def current_engine(self) -> Engine | None:
        return self._engine

    def ensure(self, model_id: str) -> reg.ModelSpec:
        spec = reg.get(model_id)
        if spec is None:
            raise reg.ComboError(f"unknown model '{model_id}'")
        if model_id != self._current_id:
            self.release()
            log.info("Loading model '%s' (engine=%s)", spec.id, spec.engine)
            engine = self._engine_factory(spec.engine)
            engine.load(spec, self._device, self._compute_type, self._hf_token, self._diarize_device)
            self._engine = engine
            self._current_id = model_id
        return spec

    def transcribe(self, model_id: str, filepath: Path, language: str, diarize_method: str) -> dict:
        self.ensure(model_id)
        assert self._engine is not None
        return self._engine.transcribe(filepath, language, diarize_method)

    def release(self) -> None:
        """Unload the resident engine and give its memory back.

        The engine's own ``unload()`` drops its model references; the manager then drops
        the engine itself before trimming, so nothing it held is still reachable.
        """
        if self._engine is not None:
            engine, self._engine, self._current_id = self._engine, None, None
            try:
                engine.unload()
            except Exception as exc:
                log.warning("engine unload failed: %s", exc)
            del engine
            trim_process_memory()

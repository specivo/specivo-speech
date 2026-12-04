"""WhisperX engine: faster-whisper transcription + wav2vec align + pyannote."""

from __future__ import annotations

import logging
from pathlib import Path

from specivo_speech.core.settings import load_engine_settings
from specivo_speech.engines.base import Engine, _free_memory
from specivo_speech.registry.model_registry import ModelSpec, whisper_model_name

log = logging.getLogger("daemon.engines.whisperx")

# Alignment models preloaded for the languages the deployment cares about.
_ALIGN_LANGS = ("th", "ru", "en")


class WhisperXEngine(Engine):
    def __init__(self) -> None:
        self.whisper_model: object | None = None
        self.align_models: dict[str, tuple] = {}
        self.diarize_pipeline: object | None = None
        self.model_name: str = ""
        self._device = "cpu"

    def load(
        self, spec: ModelSpec, device: str, compute_type: str, hf_token: str | None, diarize_device: str | None = None
    ) -> None:
        from specivo_speech.engines.whisperx_script import (
            load_align_model,
            load_diarization_pipeline,
            load_whisperx_model,
        )

        self._device = device
        self.model_name = whisper_model_name(spec)
        threads = load_engine_settings().whisper_threads
        self.whisper_model = load_whisperx_model(
            model_name=self.model_name,
            language=None,
            threads=threads,
            device=device,
            compute_type=compute_type,
        )
        self.align_models = {}
        for lang in _ALIGN_LANGS:
            result = load_align_model(language=lang, device=device)
            if result is not None:
                self.align_models[lang] = result
        self.diarize_pipeline = None
        if hf_token:
            self.diarize_pipeline = load_diarization_pipeline(hf_token=hf_token, device=diarize_device or device)

    def unload(self) -> None:
        self.whisper_model = None
        self.align_models = {}
        self.diarize_pipeline = None
        _free_memory()

    def transcribe(self, filepath: Path, language: str, diarize_method: str) -> dict:
        from specivo_speech.engines.whisperx_script import transcribe_file_raw

        align_data = self.align_models.get(language) if language != "auto" else None
        pipeline = self.diarize_pipeline if diarize_method == "pyannote" else None
        return transcribe_file_raw(
            filepath=filepath,
            whisper_model=self.whisper_model,
            align_data=align_data,
            diarize_pipeline=pipeline,
            language=language,
            device=self._device,
            recognition_only=True,  # the daemon: prepared audio only, never ffmpeg
        )

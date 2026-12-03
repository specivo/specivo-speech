"""Transcription engine adapters."""

from specivo_speech.engines.base import Engine
from specivo_speech.engines.whisperx_engine import WhisperXEngine


def engine_for(engine_name: str) -> Engine:
    if engine_name == "whisperx":
        return WhisperXEngine()
    if engine_name == "gigaam":
        from specivo_speech.engines.gigaam_engine import GigaAMEngine

        return GigaAMEngine()
    raise ValueError(f"unknown engine '{engine_name}'")


__all__ = ["Engine", "WhisperXEngine", "engine_for"]

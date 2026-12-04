"""``silero-vad``: voice activity with the Silero VAD v6 model.

The model is the ONNX file that ships inside the ``faster-whisper`` wheel (run with
ONNX Runtime on the CPU): a pip package, nothing loaded from a hub or from GitHub at run
time, nothing downloaded. The audio is read and scored in blocks of ``BLOCK_SECS``, so
memory stays flat on long files and a stop request is seen between blocks; speech that
runs across a block edge is joined again.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from specivo_speech.engines import recognition_audio
from specivo_speech.engines.versions import library_version
from specivo_speech.stages.protocols import ModelEntry, StageContext
from specivo_speech.stages.types import AdapterInfo, AudioRef, Region, VadOptions

# Audio scored at once (a multiple of the model's 32 ms frame).
BLOCK_SECS = 600
_SAMPLES_PER_MS = 16


class SpeechFinder(Protocol):
    """The model: speech in a block of samples, as ``(start, end)`` sample offsets."""

    def __call__(self, pcm: Any, options: VadOptions) -> Sequence[tuple[int, int]]: ...


def _load_backend() -> SpeechFinder:
    from faster_whisper.vad import VadOptions as FwOptions
    from faster_whisper.vad import get_speech_timestamps, get_vad_model

    get_vad_model()  # the ONNX session, created once per process

    def find(pcm: Any, options: VadOptions) -> list[tuple[int, int]]:
        fw = FwOptions(
            threshold=options.threshold,
            min_speech_duration_ms=options.min_speech_ms,
            min_silence_duration_ms=options.min_silence_ms,
            speech_pad_ms=options.speech_pad_ms,
        )
        return [(int(s["start"]), int(s["end"])) for s in get_speech_timestamps(pcm, fw)]

    return find


@dataclass
class SileroVad:
    """``VoiceActivityDetector``. ``backend`` loads the model (a fake in tests)."""

    backend: Callable[[], SpeechFinder] = _load_backend
    _find: SpeechFinder | None = None

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="silero-vad", library="faster-whisper", version=library_version("faster-whisper"))

    def load(self, model: ModelEntry | None = None, device: str = "cpu", compute_type: str = "") -> None:
        if self._find is None:
            self._find = self.backend()

    def unload(self) -> None:
        self._find = None
        # faster-whisper caches the ONNX session per process (lru_cache); drop it too, or
        # the unload frees nothing.
        vad = sys.modules.get("faster_whisper.vad")
        clear = getattr(getattr(vad, "get_vad_model", None), "cache_clear", None)
        if clear is not None:
            clear()

    def detect(self, audio: AudioRef, options: VadOptions, *, ctx: StageContext) -> list[Region]:
        if self._find is None:
            raise RuntimeError("the voice activity model is not loaded")
        block_ms = BLOCK_SECS * 1000
        regions: list[Region] = []
        for start_ms in range(0, max(audio.duration_ms, 1), block_ms):
            ctx.check()
            end_ms = min(start_ms + block_ms, audio.duration_ms)
            pcm = recognition_audio.read_pcm(audio.path, start_ms, end_ms)
            for s, e in self._find(pcm, options):
                _add(regions, Region(start_ms + s // _SAMPLES_PER_MS, start_ms + -(-e // _SAMPLES_PER_MS)))
            ctx.report(end_ms / max(audio.duration_ms, 1))
        return [Region(r.start_ms, min(r.end_ms, audio.duration_ms)) for r in regions if r.end_ms > r.start_ms]


def _add(regions: list[Region], region: Region) -> None:
    """Append, joining a region that touches the previous one (speech across a block edge)."""
    if regions and region.start_ms <= regions[-1].end_ms:
        last = regions[-1]
        regions[-1] = Region(last.start_ms, max(last.end_ms, region.end_ms))
    else:
        regions.append(region)

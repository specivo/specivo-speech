"""An installed model a worker leaves out because it can never fit its memory budget
(``engines.pool.ModelPool.left_out``): the numbers, and the settings that change them. The
worker warns of it and ``doctor`` checks it; to a client such a model is not installed."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class LeftOut:
    """``need_mb`` is what the model holds once loaded, ``decode_mb`` what is kept free to
    decode: its own need, or that of the warm model ``decodes_for`` when that is larger.
    Together they are more than ``room_mb``, the budget less what the warm models hold."""

    model_id: str
    device: str
    need_mb: int
    decode_mb: int
    room_mb: int
    budget_mb: int
    settings: tuple[str, ...]  # what changes the need or the budget, with the batch in use
    decodes_for: str | None = None

    def __str__(self) -> str:
        warm = self.budget_mb - self.room_mb
        left = f", of which warm models hold {warm} MB" if warm else ""
        decode = f"to keep free for the warm model {self.decodes_for} to decode" if self.decodes_for else "to decode"
        return (
            f"{self.model_id} is installed but does not fit this worker's memory budget, so no job can use it here: "
            f"it needs {self.need_mb + self.decode_mb} MB on {self.device} ({self.need_mb} MB loaded and "
            f"{self.decode_mb} MB {decode}), the budget is {self.budget_mb} MB{left}. "
            f"Settings that change this: {', '.join(self.settings)}"
        )


_BATCH_SETTINGS = {"faster-whisper": "WHISPER_BATCH_SIZE", "gigaam": "GIGAAM_BATCH_SIZE"}


def size_settings(adapter: str, batches: Mapping[str, int], on_gpu: bool, beside_warm: bool) -> tuple[str, ...]:
    """The settings that change the budget, or what a model of ``adapter`` needs to decode.
    ``batches``: the batch in use, by adapter, where a smaller one needs less memory."""
    names = ["WORKER_GPU_MEMORY_BUDGET_MB" if on_gpu else "WORKER_MEMORY_BUDGET_MB"]
    if adapter in batches:
        names.append(f"{_BATCH_SETTINGS[adapter]} (now {batches[adapter]})")
    if beside_warm:
        names.append("WARM_MODELS")
    return tuple(names)

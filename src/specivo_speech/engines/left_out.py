"""An installed model a worker leaves out because it can never fit its memory budget
(``engines.pool.ModelPool.left_out``): the numbers, and the settings that change them. The
worker warns of it and ``doctor`` checks it; to a client such a model is not installed."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LeftOut:
    """``need_mb`` is what the model holds once loaded, ``decode_mb`` what is kept free to
    decode; together more than ``room_mb``, the budget less what the warm models hold."""

    model_id: str
    device: str
    need_mb: int
    decode_mb: int
    room_mb: int
    budget_mb: int
    settings: tuple[str, ...]  # what changes the need or the budget, with the batch in use

    def __str__(self) -> str:
        warm = self.budget_mb - self.room_mb
        left = f", of which warm models hold {warm} MB" if warm else ""
        return (
            f"{self.model_id} is installed but does not fit this worker's memory budget, so no job can use it here: "
            f"it needs {self.need_mb + self.decode_mb} MB on {self.device} ({self.need_mb} MB loaded and "
            f"{self.decode_mb} MB to decode), the budget is {self.budget_mb} MB{left}. "
            f"Settings that change this: {', '.join(self.settings)}"
        )

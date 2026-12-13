"""The check of an inference worker's models (added in 0.4.0): an installed model that can never
fit the memory budget is not offered, and a request for its language is refused."""

from __future__ import annotations

from specivo_speech.core.error_text import safe_error
from specivo_speech.core.settings import DaemonSettings
from specivo_speech.doctor import Result, failed, passed, warned

NAME = "model_budget"


def check(settings: DaemonSettings) -> Result:
    """Counts as the worker does at start, without loading a model."""
    from specivo_speech.engines.pool import Budget, ModelPool
    from specivo_speech.registry import catalogue

    try:
        budget = Budget.from_settings(settings.worker_memory_budget_mb, settings.worker_gpu_memory_budget_mb)
        pool = ModelPool.from_settings(settings, catalogue.load(settings.models_overlay_dir), budget)
        pool.assume_warm()
        left_out, fitting = pool.left_out(), len(pool.loadable())
    except Exception as exc:
        return failed(NAME, f"the installed models could not be checked: {safe_error(exc)}")
    if left_out:
        return warned(NAME, "; ".join(map(str, left_out)))
    return passed(NAME, f"{fitting} installed models, each fits the memory budget")

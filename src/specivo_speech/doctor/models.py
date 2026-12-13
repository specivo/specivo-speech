"""The check of an inference worker's models (added in 0.4.0): an installed model that can never
fit the memory budget is not offered, and a request for its language is refused."""

from __future__ import annotations

from specivo_speech.core.error_text import safe_error
from specivo_speech.core.settings import DaemonSettings
from specivo_speech.doctor import Result, failed, passed, warned

NAME = "model_budget"


def check(settings: DaemonSettings) -> Result:
    """Counts as the worker does at start, without loading a model. A warm model that cannot be
    loaded stops the worker, so it fails here."""
    from specivo_speech.core import models_dir
    from specivo_speech.engines.pool import Budget, ModelPool
    from specivo_speech.registry import catalogue

    try:
        models_dir.check_access(settings.models_dir, read_only=True)
        budget = Budget.from_settings(settings.worker_memory_budget_mb, settings.worker_gpu_memory_budget_mb)
        pool = ModelPool.from_settings(settings, catalogue.load(settings.models_overlay_dir), budget)
        pool.assume_warm()
        left_out, loadable = pool.left_out(), pool.loadable()
    except Exception as exc:
        return failed(NAME, f"the installed models could not be checked: {safe_error(exc)}")
    if unusable := [model_id for model_id in pool.warm if model_id not in loadable]:
        why = "; ".join(str(m) for m in left_out if m.model_id in unusable) or "not installed, or not for this device"
        return failed(NAME, f"WARM_MODELS: {', '.join(unusable)} cannot be loaded, so the worker does not start: {why}")
    if left_out:
        return warned(NAME, "; ".join(map(str, left_out)))
    return passed(NAME, f"{len(loadable)} installed models, each fits the memory budget")

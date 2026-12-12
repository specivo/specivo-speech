"""The inference pools a job may be planned for (part of ``core.settings``). Added in 0.4.0."""

from __future__ import annotations

from pydantic import Field, field_validator

from specivo_speech.core import pools
from specivo_speech.core.settings_base import COMMON_CONFIG, SettingsBase


class InferencePoolSettings(SettingsBase):
    """``INFERENCE_POOLS``: the API plans every transcription for one of them; the housekeeper
    exports their queue gauges from the start. A daemon does not read it (``WORKER_POOLS``)."""

    model_config = COMMON_CONFIG

    # Comma-separated, in order of preference. `name:on_demand`: a pool whose machine is
    # started when work waits: while none of its workers lives, jobs are planned on the models
    # its last worker had, and wait. Without the flag such a pool is never chosen.
    inference_pools: str = Field(default=pools.INFERENCE, alias="INFERENCE_POOLS")

    @field_validator("inference_pools")
    @classmethod
    def _valid_inference_pools(cls, v: str) -> str:
        try:
            return ",".join(str(pool) for pool in pools.parse_inference_pools(v))
        except ValueError as exc:
            raise ValueError(f"INFERENCE_POOLS: {exc}") from None

    def planned_pools(self) -> tuple[pools.InferencePool, ...]:
        return pools.parse_inference_pools(self.inference_pools)

    def inference_pool_names(self) -> tuple[str, ...]:
        return tuple(pool.name for pool in self.planned_pools())

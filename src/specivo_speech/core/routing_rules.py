"""``ROUTING_RULES``: the deployment's routing rules, parsed (read in ``core.settings``)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RoutingRule(BaseModel):
    """One deployment routing rule: when the request's language (and tier, when given)
    match, ``use`` is the recogniser. First match wins (pipeline.planner)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    language: tuple[str, ...] | None = None
    tier: Literal["fast", "balanced", "accurate"] | None = None
    use: str = Field(min_length=1, max_length=100)

    @field_validator("language", mode="before")
    @classmethod
    def _one_or_many(cls, v: Any) -> Any:
        return (v,) if isinstance(v, str) else v


def parse_routing_rules(value: Any) -> Any:
    """``ROUTING_RULES`` is YAML (flow style fits one line), e.g.
    ``[{language: th, tier: accurate, use: whisper-th-large-v3-combined}]``."""
    if not isinstance(value, str):
        return value
    import yaml

    try:
        parsed = yaml.safe_load(value)
    except yaml.YAMLError as exc:
        raise ValueError(f"ROUTING_RULES is not valid YAML: {exc}") from exc
    return [] if parsed is None else parsed

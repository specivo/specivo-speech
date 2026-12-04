"""``/healthz`` and ``/readyz``: no key, no internals."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class Liveness(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["ok"] = "ok"


class Readiness(BaseModel):
    """Ready: the database and the blob store answer. A failing check gives 503 `not_ready`
    with no detail of which one; operators read `GET /v1/admin/status` and the logs."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ready"] = "ready"

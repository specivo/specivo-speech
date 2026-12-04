"""``/healthz`` and ``/readyz``: no key, no internals."""

from __future__ import annotations

from typing import Literal

from specivo_speech.api.v1.schemas.common import ResponseModel


class Liveness(ResponseModel):
    status: Literal["ok"] = "ok"


class Readiness(ResponseModel):
    """Ready: the database and the blob store answer. A failing check gives 503 `not_ready`
    with no detail of which one; operators read `GET /v1/admin/status` and the logs."""

    status: Literal["ready"] = "ready"

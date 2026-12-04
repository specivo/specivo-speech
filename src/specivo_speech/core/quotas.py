"""A tenant's quotas (``tenants.quotas``, a JSON object): the names and their defaults.

Set with ``specivo-speech tenants set NAME --max-priority N``. A quota that is not set
has its default.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# The highest job priority a tenant may ask for (0 to 9; higher runs first). Above the
# default needs the operator: a tenant cannot put its jobs ahead of others' by itself.
MAX_PRIORITY = "max_priority"
DEFAULT_MAX_PRIORITY = 5
PRIORITY_RANGE = range(10)


def max_priority(quotas: Mapping[str, Any] | None) -> int:
    value = (quotas or {}).get(MAX_PRIORITY)
    if isinstance(value, int) and not isinstance(value, bool) and value in PRIORITY_RANGE:
        return value
    return DEFAULT_MAX_PRIORITY

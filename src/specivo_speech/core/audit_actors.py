"""Who an audit row says acted: the one list the table, the repository and the API share."""

from __future__ import annotations

KEY = "key"  # an API request
CLI = "cli"  # an operator's command, run as the schema owner
SYSTEM = "system"  # the service itself

ACTOR_KINDS = (KEY, CLI, SYSTEM)

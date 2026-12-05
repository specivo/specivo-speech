"""Times as clients read them: RFC 3339 in UTC with milliseconds and ``Z``."""

from __future__ import annotations

from datetime import UTC, datetime


def iso_millis(at: datetime) -> str:
    """``2026-12-03T09:14:25.123Z`` (an aware time in any zone)."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

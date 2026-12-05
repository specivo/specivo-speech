"""Rendered transcript views and exports, kept in memory.

A transcript never changes, so a rendering is valid for as long as the transcript
exists; the service looks the transcript's row up (for the tenant) before it asks the
cache, so a deleted transcript or another tenant's is never served from it. Least
recently used entries go first once the budget (``TRANSCRIPT_RENDER_CACHE_MB``) is
full; an entry larger than a quarter of the budget is not kept. Only the event loop
uses it (no lock).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Hashable


class RenderCache:
    def __init__(self) -> None:
        self._entries: OrderedDict[Hashable, bytes] = OrderedDict()
        self.size = 0

    def get(self, key: Hashable) -> bytes | None:
        content = self._entries.get(key)
        if content is not None:
            self._entries.move_to_end(key)
        return content

    def put(self, key: Hashable, content: bytes, budget: int) -> None:
        if len(content) > budget // 4 or key in self._entries:
            return
        self._entries[key] = content
        self.size += len(content)
        while self.size > budget:
            _, dropped = self._entries.popitem(last=False)
            self.size -= len(dropped)

    def drop(self, first: Hashable) -> None:
        """Forget every rendering whose key starts with ``first`` (a deleted transcript's
        id: its text leaves this process's memory too, not only the store)."""
        for key in [k for k in self._entries if isinstance(k, tuple) and k and k[0] == first]:
            self.size -= len(self._entries.pop(key))

    def clear(self) -> None:
        self._entries.clear()
        self.size = 0

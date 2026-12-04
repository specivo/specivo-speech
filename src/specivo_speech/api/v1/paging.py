"""Cursors and pages of the ``/v1`` lists.

A cursor is opaque to clients: base64url of a version byte, a digest of the list's
filters, and the position (the last id read). A cursor used with other filters, or of
another version, is refused with 400 ``bad_request``.

A list whose filters the index cannot answer reads at most ``LIST_SCAN_BUDGET`` rows per
page and filters them; when they hold fewer matches than ``limit``, the page is short
(even empty) and its ``next_cursor`` resumes after the last row read. Clients stop only
when ``next_cursor`` is null.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import struct
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from specivo_speech.api.v1.errors import bad_request

CURSOR_VERSION = 1
_KIND_UUID = 1
_KIND_INT = 2
_DIGEST_BYTES = 8


def digest(filters: Mapping[str, Any]) -> bytes:
    text = json.dumps(filters, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(text.encode()).digest()[:_DIGEST_BYTES]


def encode(position: uuid.UUID | int, filters: bytes) -> str:
    if isinstance(position, uuid.UUID):
        payload = bytes([CURSOR_VERSION, _KIND_UUID]) + filters + position.bytes
    else:
        payload = bytes([CURSOR_VERSION, _KIND_INT]) + filters + struct.pack(">Q", position)
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode()


def _payload(cursor: str, filters: bytes) -> tuple[int, bytes]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
    except (binascii.Error, ValueError):
        raise bad_request("The cursor is not valid.") from None
    head = 2 + _DIGEST_BYTES
    if len(raw) < head or raw[0] != CURSOR_VERSION:
        raise bad_request("The cursor is not valid (or of an older release); start the list again.")
    if raw[2:head] != filters:
        raise bad_request("The cursor belongs to other filters; pass the same filters as for the first page.")
    return raw[1], raw[head:]


def decode_id(cursor: str | None, filters: bytes) -> uuid.UUID | None:
    if cursor is None:
        return None
    kind, rest = _payload(cursor, filters)
    if kind != _KIND_UUID or len(rest) != 16:
        raise bad_request("The cursor is not valid.")
    return uuid.UUID(bytes=rest)


def decode_int(cursor: str | None, filters: bytes) -> int | None:
    if cursor is None:
        return None
    kind, rest = _payload(cursor, filters)
    if kind != _KIND_INT or len(rest) != 8:
        raise bad_request("The cursor is not valid.")
    return struct.unpack(">Q", rest)[0]


@dataclass(frozen=True)
class Scanned[R]:
    """One page of a scan: the matching rows and where the next page starts."""

    rows: list[R]
    next_position: uuid.UUID | None


def select_page[R](
    scanned: Sequence[R], *, limit: int, read: int, matches: Callable[[R], bool], key: Callable[[R], uuid.UUID]
) -> Scanned[R]:
    """Filter the rows of one scan (``read`` was the most it could return, newest first).

    More than ``limit`` matches: a full page that ends at its last item. Otherwise, a
    scan that came back full may have more rows behind it: the next page resumes after
    the last row read, even when this one is short.
    """
    found = [row for row in scanned if matches(row)]
    if len(found) > limit:
        page = found[:limit]
        return Scanned(page, key(page[-1]))
    if len(scanned) >= read and scanned:
        return Scanned(found, key(scanned[-1]))
    return Scanned(found, None)

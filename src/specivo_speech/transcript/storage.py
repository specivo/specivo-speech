"""A transcript document as stored: canonical JSON (UTF-8, compact), compressed with zstd.

The stored bytes are written once and never changed. ``encode`` gives them together with
the size of the JSON itself, so a reader can announce the length of the decompressed
document before it streams it.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, BinaryIO

import zstandard

# zstd level 9: a long transcript shrinks to a fifth or less; compressing takes a few
# milliseconds per megabyte, once per transcript.
LEVEL = 9
# The largest decompressed document a reader accepts (a guard against a corrupt or
# hostile blob; a 24-hour transcript with word timings is far below it).
MAX_JSON_BYTES = 512 * 1024 * 1024


class DocumentTooLarge(ValueError):
    """The stored document decompresses to more than ``MAX_JSON_BYTES``."""


@dataclass(frozen=True)
class Encoded:
    content: bytes  # what the blob store keeps
    json_bytes: int  # the size of the JSON document


def canonical_json(document: dict[str, Any]) -> bytes:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def encode(document: dict[str, Any]) -> Encoded:
    raw = canonical_json(document)
    return Encoded(content=zstandard.ZstdCompressor(level=LEVEL).compress(raw), json_bytes=len(raw))


def decode(content: bytes) -> dict[str, Any]:
    """The document of stored bytes."""
    return json.loads(decompress(content))


def decompress(content: bytes) -> bytes:
    reader = zstandard.ZstdDecompressor().stream_reader(content)
    with reader:
        raw = reader.read(MAX_JSON_BYTES + 1)
    if len(raw) > MAX_JSON_BYTES:
        raise DocumentTooLarge(f"the stored transcript is larger than {MAX_JSON_BYTES} bytes")
    return raw


def json_reader(stored: BinaryIO) -> BinaryIO:
    """A stream of the JSON document over a stream of the stored bytes; closing it
    closes ``stored``."""
    return zstandard.ZstdDecompressor().stream_reader(stored, closefd=True)

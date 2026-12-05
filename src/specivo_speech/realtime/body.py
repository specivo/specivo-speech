"""The audio of a recognize request, read into memory with a size cap.

Multipart bodies are parsed in memory too, with the streaming parser underneath the
framework's form parser (which itself spools uploads over 1 MB to a temporary file, and
this worker writes no file).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import Request
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header

from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.api.v1.schemas.recognize import AUDIO_TYPES
from specivo_speech.core.settings import RealtimeSettings

if TYPE_CHECKING:
    from python_multipart.multipart import MultipartCallbacks

_MULTIPART_OVERHEAD = 64 * 1024
_AUDIO_TYPES = frozenset(AUDIO_TYPES)


def _too_large(message: str) -> ApiError:
    return ApiError(413, ErrorCode.TOO_LARGE, message)


def bad_audio(message: str) -> ApiError:
    return ApiError(400, ErrorCode.BAD_AUDIO, message)


async def _read_capped(request: Request, limit: int) -> bytes:
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > limit:
        raise _too_large(f"The body exceeds {limit} bytes.")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _too_large(f"The body exceeds {limit} bytes.")
        chunks.append(chunk)
    return b"".join(chunks)


async def read_audio(request: Request, cfg: RealtimeSettings) -> bytes:
    """The audio bytes: the body itself (an audio content type) or the ``file`` part."""
    content_type = request.headers.get("content-type", "")
    media = content_type.split(";", 1)[0].strip().lower()
    if media == "multipart/form-data":
        raw = await _read_capped(request, cfg.max_bytes + _MULTIPART_OVERHEAD)
        data = _multipart_file(content_type, raw)
    elif media in _AUDIO_TYPES:
        data = await _read_capped(request, cfg.max_bytes)
    else:
        raise ApiError(
            415,
            ErrorCode.UNSUPPORTED_MEDIA_TYPE,
            f"Content-Type must be one of {', '.join(sorted(_AUDIO_TYPES))} or multipart/form-data.",
        )
    if len(data) > cfg.max_bytes:
        raise _too_large(f"The audio exceeds {cfg.max_bytes} bytes.")
    if not data:
        raise bad_audio("The body is empty.")
    return data


_MAX_PARTS = 8


def _multipart_file(content_type: str, body: bytes) -> bytes:
    """The ``file`` part of a multipart body, parsed in memory by a streaming parser.

    At most ``_MAX_PARTS`` parts, each with few and short headers, and nested multipart is
    never descended into: a crafted body costs about as much as a plain one of its size.
    """
    _, options = parse_options_header(content_type)
    boundary = options.get(b"boundary")
    if not boundary:
        raise bad_audio("Malformed multipart body.")
    state = _Parts()
    try:
        MultipartParser(boundary, state.callbacks()).write(body)
    except _TooManyParts:
        raise bad_audio(f"The multipart body has more than {_MAX_PARTS} parts.") from None
    except MultipartParseError:
        raise bad_audio("Malformed multipart body.") from None
    if state.file is None:
        raise bad_audio("The multipart body has no 'file' part.")
    return bytes(state.file)


class _TooManyParts(Exception):
    pass


class _Parts:
    """Callbacks of the streaming parser: keep the data of the first part named ``file``."""

    def __init__(self) -> None:
        self.count = 0
        self.file: bytearray | None = None
        self._field = b""
        self._value = b""
        self._disposition = b""
        self._current: bytearray | None = None

    def callbacks(self) -> MultipartCallbacks:
        return {
            "on_part_begin": self._begin,
            "on_header_field": self._header_field,
            "on_header_value": self._header_value,
            "on_header_end": self._header_end,
            "on_headers_finished": self._headers_finished,
            "on_part_data": self._data,
            "on_part_end": self._end,
        }

    def _begin(self) -> None:
        self.count += 1
        if self.count > _MAX_PARTS:
            raise _TooManyParts
        self._disposition = b""
        self._current = None

    def _header_field(self, data: bytes, start: int, end: int) -> None:
        self._field += data[start:end]

    def _header_value(self, data: bytes, start: int, end: int) -> None:
        self._value += data[start:end]

    def _header_end(self) -> None:
        if self._field.lower() == b"content-disposition":
            self._disposition = self._value
        self._field = self._value = b""

    def _headers_finished(self) -> None:
        _, params = parse_options_header(self._disposition)
        if self.file is None and params.get(b"name") == b"file":
            self._current = bytearray()

    def _data(self, data: bytes, start: int, end: int) -> None:
        if self._current is not None:
            self._current += data[start:end]

    def _end(self) -> None:
        if self._current is not None and self.file is None:
            self.file = self._current
        self._current = None

"""The audio of a recognize request, read into memory with a size cap.

Multipart bodies are parsed in memory too, because the framework's own form parser
spools uploads over 1 MB to a temporary file, and this worker writes no file.
"""

from __future__ import annotations

import asyncio
from email.parser import BytesParser
from email.policy import HTTP

from fastapi import Request

from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.api.v1.schemas.recognize import AUDIO_TYPES
from specivo_speech.core.settings import RealtimeSettings

_MULTIPART_OVERHEAD = 64 * 1024
# A larger multipart body is parsed in a thread, not on the event loop (2 MB takes ~30 ms).
_PARSE_INLINE_BYTES = 256 * 1024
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
        if len(raw) > _PARSE_INLINE_BYTES:
            data = await asyncio.to_thread(_multipart_file, content_type, raw)
        else:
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


def _multipart_file(content_type: str, body: bytes) -> bytes:
    """The ``file`` part of a multipart body, parsed in memory."""
    message = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body
    )
    if not message.is_multipart():
        raise bad_audio("Malformed multipart body.")
    for part in message.iter_parts():
        if part.get_param("name", header="content-disposition") == "file":
            payload = part.get_payload(decode=True)
            return payload if isinstance(payload, bytes) else b""
    raise bad_audio("The multipart body has no 'file' part.")

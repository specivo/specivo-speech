"""Request bodies read by hand: multipart uploads and JSON.

The creates read their body inside the route (not as FastAPI parameters) so the
idempotency key is checked and claimed before a large upload is received.

- A multipart body takes exactly one file part, ``file``, and small text parts; an
  unknown part is ``unknown_field``. Starlette spools the file (memory, then a temporary
  file); the upload limits (``api.upload_limits``) cap it while it arrives, and the
  reader caps it once more itself (``max_body``), so a route never depends on the
  middleware alone. A disk with no room for it is 503 ``busy`` (``room_on_disk``).
- A JSON text part (``options``, ``metadata``) is validated as JSON of its model; its
  errors are named inside the part: ``location: form``, ``field: options.diarization.mode``.
"""

from __future__ import annotations

import errno
import hashlib
import logging
from collections.abc import Collection, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request
from pydantic import BaseModel, TypeAdapter, ValidationError
from starlette.datastructures import FormData, UploadFile
from starlette.types import Message

from specivo_speech.api.v1.errors import (
    ApiError,
    ErrorCode,
    FieldCode,
    FieldError,
    bad_request,
    field_errors,
    invalid_params,
    retry_later,
)
from specivo_speech.core.error_text import safe_error

MULTIPART = "multipart/form-data"
JSON = "application/json"
# A text part (file name, options, metadata) is small; the file part has its own limit.
MAX_TEXT_PART = 64 * 1024
MAX_JSON_BODY = 64 * 1024
_CHUNK = 1024 * 1024
_NO_ROOM = (errno.ENOSPC, errno.EDQUOT)

log = logging.getLogger("api.uploads")


def media_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def unsupported(accepted: Collection[str]) -> ApiError:
    return ApiError(
        415,
        ErrorCode.UNSUPPORTED_MEDIA_TYPE,
        "Content-Type must be " + " or ".join(sorted(accepted)) + ".",
        details={"accepted": sorted(accepted)},
    )


@dataclass
class Upload:
    """A multipart body: the file part and the text parts."""

    file: UploadFile
    texts: dict[str, str]
    _form: FormData | None = field(default=None, repr=False)

    async def close(self) -> None:
        if self._form is not None:
            await self._form.close()


class FormReader:
    """Reads the multipart body once, when first asked; ``close()`` frees the spooled file.
    A body past ``max_body`` bytes is cut off with 413."""

    def __init__(self, request: Request, text_parts: Collection[str], max_body: int) -> None:
        self._request = request
        self._text_parts = frozenset(text_parts)
        self._max_body = max_body
        self._upload: Upload | None = None

    async def read(self) -> Upload:
        if self._upload is None:
            capped = Request(self._request.scope, _capped(self._request.receive, self._max_body))
            self._upload = await _read_upload(capped, self._text_parts)
        return self._upload

    async def close(self) -> None:
        if self._upload is not None:
            await self._upload.close()


def _capped(receive, limit: int):
    """``receive`` that refuses a body longer than ``limit`` bytes."""
    received = 0

    async def capped() -> Message:
        nonlocal received
        message = await receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > limit:
                message_text = f"The body is larger than {limit} bytes."
                raise ApiError(413, ErrorCode.TOO_LARGE, message_text, headers={"Connection": "close"})
        return message

    return capped


@contextmanager
def room_on_disk() -> Generator[None]:
    """A full disk while an upload is spooled (``TMPDIR``) or stored answers 503 ``busy``: the
    uploads in progress give their space back when they end. Any other error passes."""
    try:
        yield
    except OSError as exc:
        if exc.errno not in _NO_ROOM:
            raise
        log.error("No room on disk for an upload: %s", safe_error(exc))
        raise retry_later(503, ErrorCode.BUSY, "The service has no room for this upload now; retry later.") from None


async def _read_upload(request: Request, text_parts: frozenset[str]) -> Upload:
    if media_type(request) != MULTIPART:
        raise unsupported({MULTIPART})
    with room_on_disk():
        form = await request.form(max_files=1, max_fields=len(text_parts) + 1, max_part_size=MAX_TEXT_PART)
    file: UploadFile | None = None
    texts: dict[str, str] = {}
    errors: list[FieldError] = []
    for name, value in form.multi_items():
        if name == "file" and not isinstance(value, str):
            file = value
        elif name in text_parts and isinstance(value, str):
            texts[name] = value
        else:
            errors.append(_form_error(name, FieldCode.UNKNOWN_FIELD, "Unknown part."))
    if file is None:
        errors.append(_form_error("file", FieldCode.MISSING, "A file part is required."))
    if errors:
        await form.close()
        raise invalid_params(errors)
    assert file is not None
    return Upload(file=file, texts=texts, _form=form)


def _form_error(name: str, code: FieldCode, message: str) -> FieldError:
    return FieldError(location="form", field=name, code=code, message=message)


def form_fields[M: BaseModel](model: type[M], texts: dict[str, str]) -> M:
    """The text parts as ``model`` (its errors located in the form)."""
    try:
        return model.model_validate(texts)
    except ValidationError as exc:
        raise invalid_params(field_errors(exc.errors(), location="form")) from None


def json_part[T](text: str | None, adapter: TypeAdapter[T], name: str) -> T | None:
    """A JSON text part, validated; errors are named ``<name>.<path>`` in the form."""
    if text is None:
        return None
    try:
        return adapter.validate_json(text)
    except ValidationError as exc:
        raise invalid_params(field_errors(exc.errors(), location="form", prefix=name)) from None


async def json_body[M: BaseModel](request: Request, model: type[M]) -> M:
    """A small JSON body as ``model``; unparsable JSON is 400, invalid fields 422."""
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_JSON_BODY:
        raise ApiError(413, ErrorCode.TOO_LARGE, f"A JSON body is at most {MAX_JSON_BODY} bytes.")
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_JSON_BODY:
            raise ApiError(413, ErrorCode.TOO_LARGE, f"A JSON body is at most {MAX_JSON_BODY} bytes.")
    try:
        return model.model_validate_json(bytes(raw))
    except ValidationError as exc:
        errors: list[Any] = exc.errors()
        if any(e.get("type") == "json_invalid" for e in errors):
            raise bad_request("The body is not valid JSON.") from None
        raise invalid_params(field_errors(errors, location="body")) from None


def content_digest(upload: UploadFile) -> tuple[int, str]:
    """Size and hex SHA-256 of a spooled file (run in a blob I/O thread); rewinds it."""
    upload.file.seek(0)
    digest = hashlib.sha256()
    size = 0
    while chunk := upload.file.read(_CHUNK):
        digest.update(chunk)
        size += len(chunk)
    upload.file.seek(0)
    return size, digest.hexdigest()

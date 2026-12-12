"""``remote-audio-transcriptions``: the widely copied multipart "audio transcriptions" shape.

One call per chunk: ``POST <endpoint><path>`` (``path`` default ``/audio/transcriptions``)
as ``multipart/form-data`` with ``file`` (the chunk as FLAC, 16 kHz mono, named
``audio.flac``), ``model`` (the catalogue entry's ``options.vendor_model``),
``response_format`` (``verbose_json``), ``language`` when the chunk's language is known
and, for a model whose catalogue entry says ``word_timings: native``,
``timestamp_granularities[]`` ``segment`` and ``word``. The credential's secret goes in
``Authorization: Bearer``. The answer is JSON: ``text``, optional ``language``,
``duration`` (seconds), ``segments`` (``start``, ``end`` in seconds, ``text``), ``words``
(``word``, ``start``, ``end``) and an optional ``usage`` object with ``cost`` and
``currency``. Because it is configured by a base URL, it also reaches self-hosted servers
that speak the same shape.

Answers: 2xx is read; 408, 429 and 5xx, a timeout or a broken connection are transient
(the runner tries again, honouring ``Retry-After``); any other status, a redirect, an
answer that is not that JSON, or an endpoint whose address the deployment does not call
is permanent (``remote_refused`` / ``remote_unavailable``). Error messages carry the status
or the egress code only, never the URL, the secret or the vendor's answer.

Catalogue options (``options`` of the entry): ``vendor_model`` (required), ``path``,
``price_per_minute`` and ``currency`` (an estimate when the vendor reports no cost),
``max_bytes`` (largest upload, default 25 MiB), ``regions`` and ``retention_note``.
"""

from __future__ import annotations

import io
import json
import logging
import re
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from specivo_speech.core.release import release_version
from specivo_speech.engines import recognition_audio
from specivo_speech.engines.remote.contract import (
    Credential,
    DispatchLog,
    RemoteLimits,
    RemoteUsage,
    Transport,
    VendorInfo,
    chunks_ms,
)
from specivo_speech.registry.catalogue import ModelEntry
from specivo_speech.stages.errors import PermanentStageError, TransientStageError
from specivo_speech.stages.protocols import StageContext
from specivo_speech.stages.types import (
    AdapterInfo,
    AudioRef,
    Chunk,
    RecognizedChunk,
    RecognizeOptions,
    RecognizerCapabilities,
    RecSegment,
    Word,
)
from specivo_speech.webhooks import egress

log = logging.getLogger("daemon.remote")

NAME = "remote-audio-transcriptions"
DEFAULT_PATH = "/audio/transcriptions"
DEFAULT_MAX_BYTES = 25 * 1024 * 1024
# Chunks of a recogniser whose entry names no ``max_chunk_ms``: ten minutes.
DEFAULT_MAX_CHUNK_MS = 600_000
_TRANSIENT = frozenset({408, 425, 429})
_REQUEST_ID = re.compile(r"^[A-Za-z0-9_.:/+-]{1,128}$")
_LANGUAGE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
_CURRENCY = re.compile(r"^[A-Z]{3}$")


class Options(BaseModel):
    """The catalogue entry's ``options`` for this adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    vendor_model: str = Field(min_length=1, max_length=200)
    path: str = Field(default=DEFAULT_PATH, pattern=r"^/[A-Za-z0-9/_.-]*$")
    price_per_minute: float | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    max_bytes: int = Field(default=DEFAULT_MAX_BYTES, ge=1024)
    regions: tuple[str, ...] = ()
    retention_note: str | None = Field(default=None, max_length=500)


def options_of(entry: ModelEntry) -> Options:
    """``ValueError`` (a pydantic one) when the entry's options do not fit this adapter."""
    return Options.model_validate(entry.options)


def check_entry(entry: ModelEntry) -> str | None:
    """Why the entry cannot run on this adapter, or None."""
    try:
        options_of(entry)
    except ValidationError as exc:
        return "; ".join(f"options.{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
    return None


# -- the request ------------------------------------------------------------------------


def _flac(audio: AudioRef, chunk: Chunk) -> bytes:
    """The chunk as FLAC, 16-bit, 16 kHz mono: decoded from the recognition audio and
    encoded again, so nothing but samples leaves (no tags of the upload)."""
    import soundfile

    pcm = recognition_audio.read_pcm(audio.path, chunk.start_ms, chunk.end_ms)
    out = io.BytesIO()
    soundfile.write(out, pcm, recognition_audio.SAMPLE_RATE, format="FLAC", subtype="PCM_16")
    return out.getvalue()


def multipart(fields: Sequence[tuple[str, str]], audio: bytes) -> tuple[bytes, str]:
    """The form's body and its content type: the text fields, then ``file``."""
    boundary = f"specivo-{uuid.uuid4().hex}"
    parts = []
    for name, value in fields:
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="audio.flac"\r\n'
            "Content-Type: audio/flac\r\n\r\n"
        ).encode()
    )
    body = b"".join(parts) + audio + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


# -- the answer -------------------------------------------------------------------------


def _seconds_ms(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return max(0, round(float(value) * 1000))


def _words(raw: Any, chunk: Chunk) -> list[Word]:
    words = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, Mapping) or not isinstance(item.get("word"), str):
            continue
        start, end = _seconds_ms(item.get("start")), _seconds_ms(item.get("end"))
        if start is None or end is None:
            continue
        start, end = _clamp(chunk, chunk.start_ms + start, chunk.start_ms + end)
        words.append(Word(item["word"].strip(), start, end))
    return [w for w in words if w.w]


def _clamp(chunk: Chunk, start: int, end: int) -> tuple[int, int]:
    start = min(max(start, chunk.start_ms), chunk.end_ms)
    return start, min(max(end, start), chunk.end_ms)


def _segment_spans(data: Mapping[str, Any], chunk: Chunk) -> list[tuple[int, int, str]]:
    spans = []
    for item in data.get("segments") or []:
        if not isinstance(item, Mapping) or not isinstance(item.get("text"), str) or not item["text"].strip():
            continue
        start, end = _seconds_ms(item.get("start")), _seconds_ms(item.get("end"))
        if start is None or end is None:
            continue
        spans.append((*_clamp(chunk, chunk.start_ms + start, chunk.start_ms + end), item["text"].strip()))
    text = data.get("text")
    if not spans and isinstance(text, str) and text.strip():
        spans.append((chunk.start_ms, chunk.end_ms, text.strip()))
    return spans


def _language(data: Mapping[str, Any], chunk: Chunk) -> str | None:
    """The chunk's routed language; else the answer's when it is a code (some servers
    answer a language's name, which is not used)."""
    if chunk.language:
        return chunk.language
    found = data.get("language")
    return found if isinstance(found, str) and _LANGUAGE.match(found) else None


def parse_answer(data: Any, chunk: Chunk, native_words: bool) -> RecognizedChunk:
    """The vendor's JSON as the chunk's result (times shifted onto the audio's timeline and
    clamped to the chunk). ``PermanentStageError`` for an answer of another shape."""
    if not isinstance(data, Mapping) or not isinstance(data.get("text", ""), str):
        raise PermanentStageError("remote_refused", "the answer is not a transcription")
    language = _language(data, chunk)
    words = _words(data.get("words"), chunk) if native_words else []
    segments = []
    for start, end, text in _segment_spans(data, chunk):
        own = tuple(w for w in words if start <= (w.start_ms + w.end_ms) // 2 <= end) if native_words else None
        segments.append(
            RecSegment(
                chunk.index,
                start,
                end,
                text,
                language=language,
                words=own or None,
                word_source="native" if own else None,
            )
        )
    return RecognizedChunk(chunk.index, language, tuple(segments))


def _cost(data: Mapping[str, Any], billable_ms: int, options: Options) -> tuple[int | None, str | None, bool]:
    """The vendor's own cost (``usage.cost`` with ``usage.currency``), else the estimate
    from the catalogue's price, else none."""
    usage = data.get("usage")
    if isinstance(usage, Mapping):
        cost, currency = usage.get("cost"), usage.get("currency")
        if isinstance(cost, int | float) and not isinstance(cost, bool) and cost >= 0:
            if isinstance(currency, str) and _CURRENCY.match(currency):
                return round(cost * 1_000_000), currency, False
    if options.price_per_minute is not None and options.currency is not None:
        return round(options.price_per_minute * billable_ms / 60_000 * 1_000_000), options.currency, True
    return None, None, False


def _request_id(headers: Mapping[str, str], data: Mapping[str, Any]) -> str | None:
    found = headers.get("x-request-id") or data.get("id")
    return found if isinstance(found, str) and _REQUEST_ID.match(found) else None


# -- the adapter ------------------------------------------------------------------------


def _retry_after(headers: Mapping[str, str]) -> float | None:
    value = headers.get("retry-after", "")
    try:
        return max(0.0, min(float(value), 600.0))
    except ValueError:
        return None


def _checked(reply: egress.Reply) -> Mapping[str, Any]:
    """A 2xx answer's JSON, or the stage error its status means."""
    status = reply.status
    if status in _TRANSIENT or status >= 500:
        raise TransientStageError(f"the vendor answered {status}", retry_after=_retry_after(reply.headers))
    if not 200 <= status < 300:
        raise PermanentStageError("remote_refused", f"the vendor answered {status}")
    try:
        data = json.loads(reply.body)
    except ValueError:
        raise PermanentStageError("remote_refused", "the answer is not JSON") from None
    if not isinstance(data, Mapping):
        raise PermanentStageError("remote_refused", "the answer is not a transcription")
    return data


@dataclass
class AudioTranscriptionsRecognizer:
    """The adapter for one job: its catalogue entry, credential, transport and log."""

    entry: ModelEntry
    credential: Credential
    transport: Transport
    dispatch: DispatchLog

    def __post_init__(self) -> None:
        self.options = options_of(self.entry)
        self._url = self.credential.endpoint.rstrip("/") + self.options.path

    # -- the contract ---------------------------------------------------------------

    def info(self) -> AdapterInfo:
        extra = [("vendor", self.credential.vendor)]
        if self.credential.region:
            extra.append(("region", self.credential.region))
        return AdapterInfo(name=NAME, library="http", location="remote", extra=tuple(extra))

    def describe(self) -> VendorInfo:
        return VendorInfo(
            vendor=self.credential.vendor,
            endpoint_host=(urlsplit(self._url).hostname or "").lower(),
            region=self.credential.region,
            regions=self.options.regions,
            retention_note=self.options.retention_note,
        )

    def limits(self) -> RemoteLimits:
        return RemoteLimits(max_file_ms=self._window(), max_bytes=self.options.max_bytes)

    def capabilities(self) -> RecognizerCapabilities:
        return RecognizerCapabilities(
            native_word_timings=self.entry.native_word_timings,
            punctuates=bool(self.entry.capability("punctuation", True)),
            detects_language=False,
            max_chunk_ms=self._window(),
            languages=self.entry.languages,
        )

    def _window(self) -> int:
        return int(self.entry.capability("max_chunk_ms") or DEFAULT_MAX_CHUNK_MS)

    def load(self, model: ModelEntry | None, device: str, compute_type: str) -> None:
        """Nothing to load: the model runs at the vendor."""

    def unload(self) -> None:
        """Nothing loaded."""

    # -- recognition ----------------------------------------------------------------

    def recognize(
        self, audio: AudioRef, chunks: Sequence[Chunk], options: RecognizeOptions, *, ctx: StageContext
    ) -> Iterator[RecognizedChunk]:
        if not chunks:
            return
        info = self.describe()
        ctx.check()
        self._check_endpoint()
        # The audit row goes in before any audio leaves.
        self.dispatch.dispatching(info, self.entry.id, len(chunks), chunks_ms(chunks))
        for chunk in chunks:
            ctx.check()
            yield self._one(audio, chunk, info)

    def _one(self, audio: AudioRef, chunk: Chunk, info: VendorInfo) -> RecognizedChunk:
        payload = _flac(audio, chunk)
        if len(payload) > self.options.max_bytes:
            raise PermanentStageError("remote_refused", "a chunk is larger than the vendor takes")
        body, content_type = multipart(self._fields(chunk), payload)
        audio_ms = chunk.end_ms - chunk.start_ms
        reply = self._send(body, content_type, audio_ms)
        data = _checked(reply)
        result = parse_answer(data, chunk, self.entry.native_word_timings)
        billable = _seconds_ms(data.get("duration")) or audio_ms
        cost, currency, estimated = _cost(data, billable, self.options)
        usage = RemoteUsage(
            billable_ms=billable,
            cost_micros=cost,
            currency=currency,
            estimated=estimated,
            vendor_request_id=_request_id(reply.headers, data),
            bytes_sent=len(payload),
        )
        self.dispatch.called(info, self.entry.id, usage)
        return result

    def _check_endpoint(self) -> None:
        """The endpoint's addresses as they resolve now (again at each connect): a refused
        one stops the stage before the audit row, so nothing is recorded as sent."""
        try:
            egress.check(egress.parse_url(self._url), self.transport.policy)
        except egress.EgressRefused as exc:
            log.warning("Remote endpoint refused (vendor %s): %s", self.credential.vendor, exc.code)
            raise PermanentStageError("remote_unavailable", f"endpoint refused: {exc.code}") from None

    def _fields(self, chunk: Chunk) -> list[tuple[str, str]]:
        fields = [("model", self.options.vendor_model), ("response_format", "verbose_json")]
        if chunk.language:
            fields.append(("language", chunk.language.split("-", 1)[0]))
        if self.entry.native_word_timings:
            fields += [("timestamp_granularities[]", "segment"), ("timestamp_granularities[]", "word")]
        return fields

    def _send(self, body: bytes, content_type: str, audio_ms: int) -> egress.Reply:
        headers = {
            "Authorization": f"Bearer {self.credential.secret.reveal()}",
            "Content-Type": content_type,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": f"specivo-speech/{release_version()}",
        }
        try:
            outgoing = egress.Outgoing(
                "POST",
                self._url,
                body,
                headers,
                timeout=self.transport.timeout_for(audio_ms),
                connect_timeout=self.transport.connect_timeout_secs,
                max_bytes=self.transport.max_response_bytes,
                keep_headers=("retry-after", "x-request-id"),
            )
            return egress.request(outgoing, self.transport.policy)
        except egress.EgressRefused as exc:
            log.warning("Remote call refused before sending (vendor %s): %s", self.credential.vendor, exc.code)
            raise PermanentStageError("remote_unavailable", f"endpoint refused: {exc.code}") from None
        except egress.SendFailed as exc:
            raise TransientStageError(f"the call to the vendor failed: {exc.code}") from None
        except egress.AnswerTooLarge:
            raise PermanentStageError("remote_refused", "the answer is too large") from None

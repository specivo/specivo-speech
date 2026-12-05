"""No content in logs, metrics or spans: the logging rule of the security design, checked end to end.

A file whose name, ``client_ref``, ``metadata``, embedded tags and transcript text all carry
a marker goes through every process that touches it: the API (upload, transcription,
transcript reads and exports, the job's events, deletion), the media worker (real ffmpeg),
the inference worker (a fake recogniser that says the marker), the housekeeper (webhook
delivery, the queue gauges, the retention sweep), and a realtime recognize call whose
recognised text carries the marker. Every log record of every logger at every level is
captured, with the spans (an in-memory OpenTelemetry exporter) and the metrics text.
The test fails when the marker, or any slice of the audio's bytes, reaches one of them.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import uuid
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from specivo_speech.core import metrics, tracing
from specivo_speech.core.ids import new_id
from specivo_speech.housekeeper.gauges import QueueGauges
from specivo_speech.housekeeper.retention import RetentionSweeper
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.queue.config import QueueConfig
from specivo_speech.stages.types import RecognizedChunk, RecSegment
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import workers
from specivo_speech.webhooks import dispatch
from specivo_speech.workers.daemon import Worker
from tests import helpers, media_samples, v1
from tests.conftest import auth_headers, operator_headers
from tests.fake_host import FakeHost
from tests.test_realtime import FakeRecognizer, _client, _h, _make, create_key
from tests.webhook_receiver import Receiver, running_receiver
from tests.webhooks_kit import config, local_settings, register

MARK = "zebra7731"
FILE_NAME = f"{MARK}-interview.wav"
CLIENT_REF = f"{MARK}-ref"
METADATA = {"topic": f"{MARK} topic"}
SPOKEN = f"The {MARK} is ready."
TAG = f"{MARK} title"


@pytest.fixture
def test_settings(tmp_path):
    return local_settings(tmp_path)


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    with running_receiver() as r:
        yield r


class _Records(logging.Handler):
    """Every record of every logger, kept as it was emitted."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        # The test's own HTTP client logs the URLs it asks for (a client_ref in a query);
        # the service never uses httpx (checked below), so its records are left out.
        if not record.name.startswith("httpx"):
            self.records.append(record)

    def texts(self) -> Iterator[str]:
        formatter = logging.Formatter()
        for record in self.records:
            yield record.getMessage()
            yield repr(record.args)
            yield repr({k: v for k, v in vars(record).items() if k not in ("args", "msg", "exc_info")})
            if record.exc_info:
                yield formatter.formatException(record.exc_info)


@pytest.fixture
def captured() -> Iterator[_Records]:
    handler = _Records()
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    # Library loggers too (uvicorn, httpx, sqlalchemy, ...): nothing is filtered on the way.
    try:
        yield handler
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing.use_provider(provider)
    try:
        yield exporter
    finally:
        tracing.shutdown()


class _SpeakingHost(FakeHost):
    """A model pool whose recogniser says the marker."""

    def __init__(self) -> None:
        super().__init__(expect_bytes=None)
        recognizer = self._adapters["recognizer"]

        def recognize(audio, chunks, options, *, ctx):
            for chunk in chunks:
                segment = RecSegment(chunk.index, chunk.start_ms, chunk.start_ms + 900, SPOKEN, language="en")
                yield RecognizedChunk(chunk.index, "en", (segment,))

        recognizer.recognize = recognize


class _SpeakingRecognizer(FakeRecognizer):
    def recognize(self, pcm, word_timestamps, language=None):
        result = super().recognize(pcm, word_timestamps, language)
        return type(result)(text=SPOKEN, text_raw=SPOKEN.lower(), words=result.words, words_raw=result.words_raw)


def _worker(store: Any, pools: tuple[str, ...], manager: Any = None) -> Worker:
    worker_id = new_id()
    with begin() as conn:
        workers.register(conn, workers.NewWorker(id=worker_id, kind=pools[0], host="node-1", version="0.3.0"))
    queue = QueueConfig(pools=pools, heartbeat_secs=0.05, lease_secs=30, poll_secs=0.01, shutdown_grace_secs=5)
    return Worker(worker_id=worker_id, manager=manager, blobs=store, config=queue, media_policy=MediaPolicy())


def _marked_audio(directory: Path) -> bytes:
    """A WAV tone whose tags carry the marker (what a probe or a tool's stderr could quote)."""
    target = directory / "tagged.wav"
    media_samples._ffmpeg(
        "-f", "lavfi", "-i", "sine=frequency=300:sample_rate=16000:duration=1",
        "-metadata", f"title={TAG}", "-metadata", f"comment={TAG}", "-c:a", "pcm_s16le", str(target),
    )  # fmt: skip
    return target.read_bytes()


def _audio_slices(audio: bytes) -> list[str]:
    """Pieces of the audio's samples as a log line could show them (hex, repr)."""
    middle = audio[len(audio) // 2 : len(audio) // 2 + 24]
    return [middle.hex(), repr(middle)[2:-1], middle[:12].hex(), base64.b64encode(middle).decode()]


def _leaks(texts: Sequence[str], needles: Sequence[str]) -> list[str]:
    found = []
    for text in texts:
        lowered = text.lower()
        found += [f"{needle!r} in {text[:300]!r}" for needle in needles if needle.lower() in lowered]
    return found


def _span_texts(exporter: InMemorySpanExporter) -> list[str]:
    out = []
    for span in exporter.get_finished_spans():
        out.append(span.name)
        out.append(json.dumps(dict(span.attributes or {}), default=str))
        out += [json.dumps({"name": e.name, **dict(e.attributes or {})}, default=str) for e in span.events]
        out.append(span.status.description or "")
        out.append(json.dumps(dict(span.resource.attributes), default=str))
    return out


async def _batch_flow(client: AsyncClient, store: Any, audio: bytes, receiver: Receiver) -> str:
    """Upload, transcribe through both pools, read and export the transcript, deliver its
    webhook. Returns the file's id."""
    await register(client, receiver.url)
    resp = await client.post(
        "/v1/files",
        data={"client_ref": CLIENT_REF, "metadata": json.dumps(METADATA)},
        files={"file": (FILE_NAME, audio, "audio/wav")},
        headers={**auth_headers(), "traceparent": f"00-{'4' * 32}-{'5' * 16}-01"},
    )
    assert resp.status_code == 201, resp.text
    file_id = resp.json()["id"]
    body = {"file_id": file_id, "language": "en", "client_ref": CLIENT_REF, "metadata": METADATA}
    resp = await client.post("/v1/transcriptions", json=body, headers=auth_headers())
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["id"]

    assert _worker(store, ("media",)).round(threading.Event())
    assert _worker(store, ("inference",), _SpeakingHost()).round(threading.Event())

    job = (await client.get(f"/v1/jobs/{job_id}", headers=auth_headers())).json()
    assert job["status"] == "succeeded", job
    transcript_id = job["result"]["transcript_id"]
    for fmt in ("json", "txt", "vtt", "srt"):
        resp = await client.get(f"/v1/transcripts/{transcript_id}?format={fmt}", headers=auth_headers())
        assert resp.status_code == 200, resp.text
        assert MARK in resp.text  # the content is in the answers, and only there
    assert (await client.get(f"/v1/jobs/{job_id}/events", headers=auth_headers())).status_code == 200
    resp = await client.get("/v1/jobs", params={"client_ref": CLIENT_REF}, headers=auth_headers())
    assert resp.status_code == 200 and [j["id"] for j in resp.json()["data"]] == [job_id]

    dispatch.fan_out()
    dispatch.deliver_due(config())
    assert receiver.received, "no webhook delivered"
    return file_id


async def test_no_content_reaches_logs_metrics_or_spans(
    client: AsyncClient, north, test_settings, tmp_path: Path, receiver: Receiver, captured: _Records, spans
) -> None:
    store = helpers.store_of(test_settings)
    audio = _marked_audio(tmp_path)
    file_id = await _batch_flow(client, store, audio, receiver)

    # the housekeeper's reads and sweeps
    assert QueueGauges().refresh()
    RetentionSweeper(store, test_settings.retention_limits()).run_once()
    assert (await client.delete(f"/v1/files/{file_id}", headers=auth_headers())).status_code == 204
    # an operator's views
    assert (await client.get("/v1/admin/status", headers=operator_headers())).status_code == 200
    assert (await client.get("/metrics", headers=operator_headers())).status_code == 200

    # a realtime recognize call that hears the marker
    key = create_key(north, "phone", ["recognize"])
    app, _ = _make(None, recognizer=_SpeakingRecognizer())
    async with _client(app) as c:
        resp = await c.post("/v1/recognize", content=audio, headers=_h(key))
    assert resp.status_code == 200 and MARK in resp.text

    needles = [MARK, *_audio_slices(audio)]
    texts = list(captured.texts())
    loggers = {record.name for record in captured.records}
    assert {"daemon.worker", "daemon.media", "housekeeper.retention", "realtime"} <= loggers, loggers
    assert _leaks(texts, needles) == []
    span_texts = _span_texts(spans)
    assert any(name == "job" for name in span_texts) and any(name == "stage" for name in span_texts)
    assert _leaks(span_texts, needles) == []
    assert _leaks([metrics.render().decode()], needles) == []


def test_the_service_never_logs_through_httpx() -> None:
    """What makes leaving the test client's ``httpx`` records out of the capture safe."""
    source = Path(__file__).parent.parent / "src" / "specivo_speech"
    assert not [p for p in source.rglob("*.py") if "httpx" in p.read_text(encoding="utf-8")]


class _FailingHost(FakeHost):
    """A model pool whose recogniser fails with the marker in its message."""

    def __init__(self) -> None:
        super().__init__(expect_bytes=None)

        def recognize(audio, chunks, options, *, ctx):
            raise RuntimeError(f"engine broke on {SPOKEN}")

        self._adapters["recognizer"].recognize = recognize


async def test_a_failure_whose_message_quotes_content_reaches_no_log_span_or_metric(
    client: AsyncClient, north, test_settings, tmp_path: Path, captured: _Records, spans
) -> None:
    """An engine error that quotes the transcript: the stage runner reports its type,
    spans keep the type and never the message (status description included), metrics
    carry codes only."""
    store = helpers.store_of(test_settings)
    file = await v1.upload(client, content=_marked_audio(tmp_path), part_name=FILE_NAME)
    resp = await client.post(
        "/v1/transcriptions", json={"file_id": file["id"], "language": "en"}, headers=auth_headers()
    )
    assert resp.status_code == 202, resp.text
    assert _worker(store, ("media",)).round(threading.Event())
    assert _worker(store, ("inference",), _FailingHost()).round(threading.Event())
    finished = spans.get_finished_spans()
    assert any(s.attributes and "error.type" in s.attributes for s in finished)
    assert any(record.levelno >= logging.WARNING for record in captured.records)
    assert _leaks(list(captured.texts()), [MARK]) == []
    assert _leaks(_span_texts(spans), [MARK]) == []
    assert _leaks([metrics.render().decode()], [MARK]) == []


def test_no_service_logger_hides_its_records() -> None:
    """The capture above sees what reaches the root logger: no module of the service
    turns propagation off (uvicorn's access log has its own filter, ``cli._NoQueryString``)."""
    source = Path(__file__).parent.parent / "src" / "specivo_speech"
    assert not [p for p in source.rglob("*.py") if "propagate" in p.read_text(encoding="utf-8")]


def test_the_capture_catches_a_leak(captured: _Records) -> None:
    """The check above would fail on a leaking line (the capture sees every logger and level)."""
    logging.getLogger("somewhere.deep").debug("file %s", FILE_NAME)
    assert _leaks(list(captured.texts()), [MARK])


def test_the_job_id_and_request_id_are_on_the_records(captured: _Records) -> None:
    from specivo_speech.core import logs

    captured.addFilter(logs.ContextFilter())
    token = logs.set_request_id("req-1")
    try:
        with logs.bind_job(uuid.UUID(int=7)):
            logging.getLogger("daemon.job").info("step")
    finally:
        logs.reset_request_id(token)
    record = captured.records[-1]
    assert (getattr(record, "request_id", None), getattr(record, "job_id", None)) == ("req-1", str(uuid.UUID(int=7)))

"""Remote engines: the four policy levels, vendor credentials, the generic adapter against a
local fake vendor, and what a dispatch leaves behind (audit row, usage, transcript).

No real vendor is called and no real vendor key is used: the vendor is an HTTP server on
127.0.0.1 inside the test, reached through a deployment credential with loopback allowed
(``REMOTE_ENGINES_ALLOW_CIDRS``, ``REMOTE_ENGINES_ALLOW_HTTP_LOOPBACK``).
"""

from __future__ import annotations

import io
import ipaddress
import json
import logging
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile
from httpx import AsyncClient
from sqlalchemy import select

from specivo_speech.api.v1.services import capabilities
from specivo_speech.core import remote_policy
from specivo_speech.core.ids import new_id
from specivo_speech.core.remote_policy import RemotePolicy
from specivo_speech.core.secrets import VENDOR_CREDENTIALS, SecretBox, secret_box
from specivo_speech.core.settings import Settings
from specivo_speech.engines.remote import contract, transcriptions
from specivo_speech.net import egress
from specivo_speech.net import vendor_credentials as credentials
from specivo_speech.registry import catalogue
from specivo_speech.registry.catalogue import Catalogue, ModelEntry
from specivo_speech.stages.errors import PermanentStageError, TransientStageError
from specivo_speech.stages.types import AudioRef, Chunk
from specivo_speech.store import guard
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import consumption, keys, tenants, usage, vendor_credentials
from specivo_speech.store.repos.vendor_credentials import NewCredential
from specivo_speech.store.tables import audit_log, jobs, usage_records
from specivo_speech.workers.daemon import Worker
from tests import helpers
from tests.conftest import TEST_SECRET_KEY, Tenant, auth_headers, get_test_settings, store_key
from tests.fake_host import FakeHost

REMOTE_ID = "example-cloud-stt-1"
VENDOR = "example-cloud"
SECRET = "vendor-secret-value-9f3c1d7e"
REMOTE_ENTRY: dict[str, Any] = {
    "id": REMOTE_ID,
    "label": "Example cloud speech-to-text",
    "kind": "recognizer",
    "adapter": transcriptions.NAME,
    "location": "remote",
    "vendor": VENDOR,
    "languages": ["en", "th"],
    "tier": "balanced",
    "capabilities": {"word_timings": "none", "punctuation": True, "language_detection": False},
    "licence": {"terms_url": "https://example.com/terms"},
    "options": {
        "vendor_model": "example-model",
        "price_per_minute": 0.006,
        "currency": "USD",
        # The operator's list: where a tenant's own credential may send, and that region.
        "endpoints": [
            {"url": "https://api.example.com/v1", "region": "eu-west"},
            {"url": "https://us.api.example.com/v1", "region": "us-east"},
        ],
    },
}
LISTED = "https://api.example.com/v1"


def _key() -> str:
    from specivo_speech.core import keys as keygen

    return keygen.KEY_PREFIX + "north-remote-key-for-the-api-tests-0003"


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {_key()}"}


@pytest.fixture
def remote_catalogue(monkeypatch: pytest.MonkeyPatch) -> Catalogue:
    """The built-in catalogue plus one remote model, as an operator's overlay adds it."""
    base = catalogue.cached()
    entry = ModelEntry.model_validate(REMOTE_ENTRY)
    found = Catalogue(entries={**base.entries, entry.id: entry})
    monkeypatch.setattr(capabilities, "catalogue_of", lambda settings: found)
    return found


def _api_settings(tmp_path: Path, *, enabled: bool) -> Settings:
    return get_test_settings(tmp_path).model_copy(update={"remote_engines_enabled": enabled})


@pytest.fixture
def worker_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The daemon's environment: remote engines on, loopback allowed for the fake vendor."""
    monkeypatch.setenv("REMOTE_ENGINES_ENABLED", "true")
    monkeypatch.setenv("SPEECH_SECRET_KEY", TEST_SECRET_KEY)
    monkeypatch.setenv("REMOTE_ENGINES_ALLOW_CIDRS", "127.0.0.0/8")
    monkeypatch.setenv("REMOTE_ENGINES_ALLOW_HTTP_LOOPBACK", "true")


# -- the fake vendor -------------------------------------------------------------------------


@dataclass
class Vendor:
    url: str
    calls: list[dict[str, Any]] = field(default_factory=list)
    status: int = 200
    statuses: list[int] = field(default_factory=list)  # one per call first, then ``status``
    raw: bytes | None = None  # an answer that is not ``answer`` as JSON
    on_call: Any = None  # called (in the server's thread) before answering
    answer: dict[str, Any] = field(
        default_factory=lambda: {
            "text": "Good morning.",
            "language": "en",
            "duration": 1.5,
            "segments": [{"start": 0.0, "end": 1.5, "text": "Good morning."}],
        }
    )


@pytest.fixture
def vendor() -> Iterator[Vendor]:
    state = Vendor(url="")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 (the stdlib's name)
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            state.calls.append({"path": self.path, "headers": dict(self.headers), "body": body})
            if state.on_call is not None:
                state.on_call(len(state.calls))
            data = state.raw if state.raw is not None else json.dumps(state.answer).encode()
            self.send_response(state.statuses.pop(0) if state.statuses else state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Request-Id", "req-0001")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (the stdlib's name)
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state
    server.shutdown()
    server.server_close()


def _flac(ms: int = 1500) -> bytes:
    """Synthetic audio: a quiet tone, FLAC 16 kHz mono."""
    t = np.arange(16 * ms) / 16000
    out = io.BytesIO()
    soundfile.write(out, (0.1 * np.sin(2 * np.pi * 440 * t)).astype("float32"), 16000, format="FLAC")
    return out.getvalue()


def _box() -> SecretBox:
    box = secret_box(TEST_SECRET_KEY, purpose=VENDOR_CREDENTIALS)
    assert box is not None
    return box


def _deployment_credential(url: str, region: str | None = None) -> uuid.UUID:
    sealed = credentials.seal(_box(), SECRET, None, VENDOR, url)
    with begin() as conn:
        return vendor_credentials.put_deployment(conn, NewCredential(new_id(), VENDOR, url, sealed, region=region)).id


def _own_credential(tenant: Tenant, url: str) -> uuid.UUID:
    sealed = credentials.seal(_box(), SECRET, tenant.id, VENDOR, url)
    with begin() as conn:
        return vendor_credentials.put(conn, tenant.context, NewCredential(new_id(), VENDOR, url, sealed)).id


def _allow_tenant(
    tenant: Tenant, vendors: list[str] | None = None, regions: list[str] | None = None, *, own: bool = False
) -> None:
    with begin() as conn:
        tenants.set_policy(conn, tenant.id, remote_policy.TENANT_VENDORS_KEY, [VENDOR] if vendors is None else vendors)
        if regions is not None:
            tenants.set_policy(conn, tenant.id, remote_policy.TENANT_REGIONS_KEY, regions)
        tenants.set_policy(conn, tenant.id, remote_policy.TENANT_OWN_CREDENTIALS_KEY, True if own else None)


def _remote_key(tenant: Tenant, allowed: bool = True) -> None:
    store_key(tenant, _key(), ["admin"], name="remote")
    if allowed:
        with begin() as conn:
            prefix = next(k.prefix for k in keys.list_for_tenant(conn, tenant.context) if k.name == "remote")
            assert keys.set_remote_allowed(conn, prefix, True)


def _all_on(tenant: Tenant, url: str, *, own: bool = False) -> None:
    _deployment_credential(url)
    _allow_tenant(tenant, own=own)
    _remote_key(tenant)


# -- 1. the policy ---------------------------------------------------------------------------


def _policy(**kw: Any) -> RemotePolicy:
    given: dict[str, Any] = {
        "enabled": True,
        "tenant_policy": {"remote_vendors": [VENDOR]},
        "key_allowed": True,
        "processing": "any",
    }
    return RemotePolicy.of(**{**given, **kw})


def test_by_default_nothing_may_leave() -> None:
    assert RemotePolicy().refusal(VENDOR) == remote_policy.DEPLOYMENT
    assert RemotePolicy.of(enabled=False, tenant_policy=None, key_allowed=False).refusal(VENDOR) == "deployment"
    assert not RemotePolicy().any_remote


def test_every_level_allowing_lets_a_vendor_through() -> None:
    assert _policy().refusal(VENDOR) is None
    assert _policy().any_remote


@pytest.mark.parametrize(
    ("change", "level"),
    [
        ({"enabled": False}, "deployment"),
        ({"tenant_policy": None}, "tenant"),
        ({"tenant_policy": {"remote_vendors": []}}, "tenant"),
        ({"tenant_policy": {"remote_vendors": ["another-vendor"]}}, "tenant"),
        ({"tenant_policy": {"remote_vendors": "example-cloud"}}, "tenant"),  # malformed: nothing
        ({"key_allowed": False}, "key"),
        ({"processing": "local"}, "request"),
        ({"processing": "unknown"}, "request"),  # anything but "any" is local
    ],
)
def test_each_level_alone_refuses(change: dict[str, Any], level: str) -> None:
    assert _policy(**change).refusal(VENDOR) == level


def test_regions_narrow_further() -> None:
    policy = _policy(tenant_policy={"remote_vendors": [VENDOR], "remote_regions": ["eu-west"]})
    assert policy.refusal(VENDOR, "eu-west") is None
    assert policy.refusal(VENDOR, "us-east") == "region"
    assert policy.refusal(VENDOR, None) == "region"


def test_names_are_checked() -> None:
    assert remote_policy.parse_names([" Example-Cloud ", "example-cloud"]) == ["example-cloud"]
    with pytest.raises(ValueError):
        remote_policy.parse_names(["no spaces"])


def test_a_remote_entry_is_checked() -> None:
    entry = ModelEntry.model_validate(REMOTE_ENTRY)
    assert entry.cost() == 0 and entry.devices == ()
    for broken in ({"vendor": None}, {"adapter": "faster-whisper"}, {"kind": "aligner"}):
        with pytest.raises(ValueError):
            ModelEntry.model_validate({**REMOTE_ENTRY, **broken})
    assert transcriptions.check_entry(entry) is None
    assert transcriptions.check_entry(ModelEntry.model_validate({**REMOTE_ENTRY, "options": {}})) is not None


# -- 2. the API: what a key sees and may pin ------------------------------------------------


async def _capability_ids(client: AsyncClient, headers: dict[str, str]) -> set[str]:
    resp = await client.get("/v1/models", headers=headers)
    assert resp.status_code == 200
    return {m["id"] for m in resp.json()["data"]}


async def _upload(client: AsyncClient, headers: dict[str, str]) -> str:
    resp = await client.post("/v1/files", headers=headers, files={"file": ("a.flac", _flac(), "audio/flac")})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _transcription(file_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "file_id": file_id,
        "language": "en",
        "models": {"recognition": REMOTE_ID},
        "word_timings": "off",
        "diarization": "off",
        **extra,
    }


@pytest.fixture
def remote_worker(client: AsyncClient, remote_catalogue: Catalogue) -> None:
    """The only live inference worker has the remote model too (its deployment switch is on)."""
    from sqlalchemy import delete

    from specivo_speech.store.tables import workers

    with guard.unguarded(), begin() as conn:
        conn.execute(delete(workers))
    helpers.register_inference_worker([*helpers.TEST_MODELS, REMOTE_ID])


async def test_with_defaults_a_remote_model_is_neither_shown_nor_planned(
    client: AsyncClient, north: Tenant, remote_worker: None, tmp_path: Path, vendor: Vendor
) -> None:
    """Only the worker's level is on: the API's deployment switch, the tenant and the key
    are at their defaults (and a credential exists)."""
    from specivo_speech.api.main import app
    from specivo_speech.core.settings import get_settings

    app.dependency_overrides[get_settings] = lambda: _api_settings(tmp_path, enabled=False)
    _deployment_credential(vendor.url)
    _remote_key(north, allowed=False)
    assert REMOTE_ID not in await _capability_ids(client, _headers())
    caps = (await client.get("/v1/capabilities", headers=_headers())).json()
    assert caps["features"]["remote_engines"] is False
    file_id = await _upload(client, _headers())
    resp = await client.post("/v1/transcriptions", headers=_headers(), json=_transcription(file_id))
    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["code"] == "policy_forbids_remote" and error["details"]["level"] == "deployment"
    assert vendor.calls == []


@pytest.mark.parametrize("off", ["deployment", "tenant", "key", "credential"])
async def test_each_level_off_refuses_a_pinned_remote_model(
    client: AsyncClient, north: Tenant, remote_worker: None, tmp_path: Path, vendor: Vendor, off: str
) -> None:
    from specivo_speech.api.main import app
    from specivo_speech.core.settings import get_settings

    app.dependency_overrides[get_settings] = lambda: _api_settings(tmp_path, enabled=off != "deployment")
    if off != "credential":
        _deployment_credential(vendor.url)
    if off != "tenant":
        _allow_tenant(north)
    _remote_key(north, allowed=off != "key")
    assert REMOTE_ID not in await _capability_ids(client, _headers())
    file_id = await _upload(client, _headers())
    resp = await client.post("/v1/transcriptions", headers=_headers(), json=_transcription(file_id))
    assert resp.status_code == 422, resp.text
    assert resp.json()["error"]["details"]["level"] == off


async def test_with_every_level_on_a_remote_model_is_shown_and_planned(
    client: AsyncClient, north: Tenant, remote_worker: None, tmp_path: Path, vendor: Vendor
) -> None:
    from specivo_speech.api.main import app
    from specivo_speech.core.settings import get_settings

    app.dependency_overrides[get_settings] = lambda: _api_settings(tmp_path, enabled=True)
    _all_on(north, vendor.url)
    assert REMOTE_ID in await _capability_ids(client, _headers())
    caps = (await client.get("/v1/capabilities", headers=_headers())).json()
    assert caps["features"]["remote_engines"] is True
    # another key of the same tenant (remote not allowed) does not see it
    assert REMOTE_ID not in await _capability_ids(client, auth_headers())
    file_id = await _upload(client, _headers())
    resp = await client.post("/v1/transcriptions", headers=_headers(), json=_transcription(file_id))
    assert resp.status_code == 202, resp.text
    job = resp.json()
    assert job["request"]["transcription"]["models"]["recognition"] == REMOTE_ID
    assert job["request"]["transcription"]["processing"] == "any"
    # the request narrows: processing local refuses the pin
    resp = await client.post("/v1/transcriptions", headers=_headers(), json=_transcription(file_id, processing="local"))
    assert resp.status_code == 422 and resp.json()["error"]["details"]["level"] == "request"
    # unpinned and local: planned on a local model
    body = {**_transcription(file_id, processing="local"), "models": None}
    resp = await client.post("/v1/transcriptions", headers=_headers(), json=body)
    assert resp.status_code == 202, resp.text
    assert resp.json()["request"]["transcription"]["models"]["recognition"] != REMOTE_ID


@pytest.mark.parametrize(
    ("setting", "offered"),
    [("inference", False), ("gpu,inference", True)],
    ids=["in the same pool", "in a pool of its own"],
)
async def test_a_worker_without_the_remote_model_takes_it_away_only_from_its_own_pool(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    tmp_path: Path,
    vendor: Vendor,
    setting: str,
    offered: bool,
) -> None:
    from specivo_speech.api.main import app
    from specivo_speech.core.settings import get_settings

    settings = _api_settings(tmp_path, enabled=True).model_copy(update={"inference_pools": setting})
    app.dependency_overrides[get_settings] = lambda: settings
    _all_on(north, vendor.url)
    helpers.register_inference_worker(helpers.TEST_MODELS, pool=setting.split(",")[0])
    assert (REMOTE_ID in await _capability_ids(client, _headers())) is offered
    file_id = await _upload(client, _headers())
    resp = await client.post("/v1/transcriptions", headers=_headers(), json=_transcription(file_id))
    assert resp.status_code == (202 if offered else 422), resp.text
    if offered:
        assert resp.json()["plan"]["pool"] == "inference"


# -- 3. a job that runs remotely --------------------------------------------------------------


class RemoteHost(FakeHost):
    """The fake pool of a worker that may run the remote model (``ModelPool.remote``)."""

    def __init__(self, found: Catalogue, **kw: Any) -> None:
        super().__init__(expect_bytes=None, **kw)
        self.catalogue = found
        self.remote = (REMOTE_ID,)


def _run_one(settings: Settings, found: Catalogue) -> None:
    worker_id = helpers.register_inference_worker([*helpers.TEST_MODELS, REMOTE_ID])
    from specivo_speech.queue.config import QueueConfig

    config = QueueConfig(heartbeat_secs=0.05, lease_secs=30, backoff_secs=60, poll_secs=0.01, shutdown_grace_secs=5)
    worker = Worker(worker_id=worker_id, manager=RemoteHost(found), blobs=helpers.store_of(settings), config=config)
    assert worker.round(threading.Event())


def _rows(table) -> list[dict[str, Any]]:
    with guard.unguarded(), begin() as conn:
        return [dict(r) for r in conn.execute(select(table)).mappings()]


async def _submit_remote(
    client: AsyncClient, north: Tenant, tmp_path: Path, vendor: Vendor, *, own: bool = False
) -> tuple[Settings, str]:
    from specivo_speech.api.main import app
    from specivo_speech.core.settings import get_settings

    settings = _api_settings(tmp_path, enabled=True)
    app.dependency_overrides[get_settings] = lambda: settings
    _all_on(north, vendor.url, own=own)
    upload = await client.post("/v1/files", headers=_headers(), files={"file": ("a.flac", b"x", "audio/flac")})
    assert upload.status_code == 201
    file_id = uuid.UUID(upload.json()["id"])
    # the media worker's part: a recognition copy of real (synthetic) audio
    helpers.add_recognition_copy(helpers.store_of(settings), north.context, file_id, content=_flac())
    resp = await client.post("/v1/transcriptions", headers=_headers(), json=_transcription(str(file_id)))
    assert resp.status_code == 202, resp.text
    return settings, resp.json()["id"]


async def test_with_every_level_on_a_job_runs_remotely_and_says_so(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    settings, job_id = await _submit_remote(client, north, tmp_path, vendor)
    _run_one(settings, remote_catalogue)
    job = (await client.get(f"/v1/jobs/{job_id}", headers=_headers())).json()
    assert job["status"] == "succeeded", job
    (call,) = vendor.calls
    assert call["path"] == "/v1/audio/transcriptions"
    assert call["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert b"fLaC" in call["body"] and b'name="model"' in call["body"] and b"example-model" in call["body"]
    # nothing of the tenant, the job or the upload goes with it
    assert job_id.encode() not in call["body"] and str(north.id).encode() not in call["body"]
    assert b"a.flac" not in call["body"]
    # the transcript says where the recognition ran
    transcript = (await client.get(f"/v1/jobs/{job_id}/transcript", headers=_headers())).json()
    stages = {s["stage"]: s for s in transcript["stages"]}
    recognition = stages["recognition"]
    assert (recognition["location"], recognition["vendor"]) == ("remote", VENDOR)
    assert "device" not in recognition or recognition["device"] is None
    assert stages["vad"]["location"] == "local"
    assert transcript["segments"][0]["text"] == "Good morning."
    # usage: the call (vendor, cost estimated from the catalogue's price) and the job
    rows = {r["kind"]: r for r in _rows(usage_records)}
    remote_call = rows[usage.REMOTE_CALL]
    assert (remote_call["location"], remote_call["vendor"], remote_call["audio_ms"]) == ("remote", VENDOR, 1500)
    assert remote_call["cost_micros"] == 150 and remote_call["currency"] == "USD" and remote_call["cost_estimated"]
    assert remote_call["vendor_request_id"] == "req-0001" and remote_call["bytes_out"] > 0
    assert job["result"]["remote_usage"] == [
        {
            "vendor": VENDOR,
            "model": REMOTE_ID,
            "calls": 1,
            "failed_calls": 0,
            "audio_ms": 1500,
            "cost_micros": 150,
            "currency": "USD",
            "cost_estimated": True,
        }
    ]
    # the remote call's audio is not counted twice against the batch audio quota
    with begin() as conn:
        assert consumption.used_audio_ms(conn, north.context, "day") == rows["transcription"]["audio_ms"]
    # the audit row of the dispatch: where it went, never content or the secret
    (dispatched,) = [r for r in _rows(audit_log) if r["action"] == "remote.dispatched"]
    details = dispatched["details"]
    assert (details["job_id"], details["vendor"], details["endpoint_host"]) == (job_id, VENDOR, "127.0.0.1")
    assert details["file_id"] == str(_job_row(north, job_id).input_file_id)
    assert details["credential_scope"] == "deployment" and details["chunks"] == 1 and details["audio_ms"] == 1500
    _never_shows_the_secret(caplog, job)


def _never_shows_the_secret(caplog: pytest.LogCaptureFixture, *answers: Any) -> None:
    assert SECRET not in caplog.text
    for answer in answers:
        assert SECRET not in json.dumps(answer, default=str)
    for table in (jobs, audit_log, usage_records):
        assert SECRET not in json.dumps(_rows(table), default=str)
    for row in _rows(vendor_credentials_table()):
        assert SECRET not in row["sealed_secret"]


def vendor_credentials_table(*, own: bool = False):
    from specivo_speech.store.tables import deployment_vendor_credentials
    from specivo_speech.store.tables import vendor_credentials as own_credentials

    return own_credentials if own else deployment_vendor_credentials


async def test_the_policy_is_checked_again_when_the_job_runs(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
) -> None:
    settings, job_id = await _submit_remote(client, north, tmp_path, vendor)
    _allow_tenant(north, vendors=[])  # the tenant withdraws the vendor after the submit
    _run_one(settings, remote_catalogue)
    job = (await client.get(f"/v1/jobs/{job_id}", headers=_headers())).json()
    assert job["status"] == "failed" and job["error"]["code"] == "policy_forbids_remote"
    assert vendor.calls == []
    assert not [r for r in _rows(audit_log) if r["action"] == "remote.dispatched"]


async def test_a_worker_with_remote_engines_off_sends_nothing(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, job_id = await _submit_remote(client, north, tmp_path, vendor)
    monkeypatch.setenv("REMOTE_ENGINES_ENABLED", "false")
    _run_one(settings, remote_catalogue)
    job = (await client.get(f"/v1/jobs/{job_id}", headers=_headers())).json()
    assert job["status"] == "failed" and job["error"]["code"] == "policy_forbids_remote"
    assert vendor.calls == []


async def test_a_vendor_refusal_never_shows_the_secret(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    vendor.status = 401
    vendor.answer = {"error": {"message": f"invalid key {SECRET}"}}  # a vendor that echoes the key back
    settings, job_id = await _submit_remote(client, north, tmp_path, vendor)
    _run_one(settings, remote_catalogue)
    job = (await client.get(f"/v1/jobs/{job_id}", headers=_headers())).json()
    assert job["status"] == "failed" and job["error"]["code"] == "remote_refused"
    events = (await client.get(f"/v1/jobs/{job_id}/events", headers=_headers())).json()
    _never_shows_the_secret(caplog, job, events)


# -- 4. the adapter on its own --------------------------------------------------------------


@dataclass
class _Log:
    dispatched: list[tuple[str, int, int]] = field(default_factory=list)
    calls: list[contract.RemoteUsage] = field(default_factory=list)
    rechecks: int = 0
    refuse_after: int | None = None  # rechecks that pass before one refuses

    def dispatching(self, info: contract.VendorInfo, model_id: str, chunks: int, audio_ms: int) -> None:
        self.dispatched.append((info.endpoint_host, chunks, audio_ms))

    def recheck(self) -> None:
        self.rechecks += 1
        if self.refuse_after is not None and self.rechecks > self.refuse_after:
            raise PermanentStageError("policy_forbids_remote", "tenant")

    def called(self, info: contract.VendorInfo, model_id: str, used: contract.RemoteUsage) -> None:
        self.calls.append(used)


class _Ctx:
    def check(self) -> None:
        pass

    def report(self, progress: float) -> None:
        pass


CTX: Any = _Ctx()


def _adapter(
    url: str, scope: str = "deployment", log: _Log | None = None
) -> transcriptions.AudioTranscriptionsRecognizer:
    entry = ModelEntry.model_validate(REMOTE_ENTRY)
    credential = contract.Credential(new_id(), scope, VENDOR, url, None, contract.Secret(SECRET))  # ty: ignore[invalid-argument-type]
    policy = egress.EgressPolicy(
        allow=(ipaddress.ip_network("127.0.0.0/8"),) if scope == "deployment" else (),
        http_loopback=scope == "deployment",
    )
    dispatch = log or _Log()
    return transcriptions.AudioTranscriptionsRecognizer(entry, credential, contract.Transport(policy), dispatch)


def _recognize(adapter: Any, tmp_path: Path) -> list[Any]:
    path = tmp_path / "audio.flac"
    path.write_bytes(_flac())
    chunks = [Chunk(0, 0, 1500, language="en")]
    from specivo_speech.stages.types import RecognizeOptions

    return list(adapter.recognize(AudioRef(path=path, duration_ms=1500), chunks, RecognizeOptions(), ctx=_Ctx()))


def test_the_adapter_reads_the_vendor_answer(vendor: Vendor, tmp_path: Path) -> None:
    vendor.answer = {**vendor.answer, "usage": {"cost": 0.0002, "currency": "EUR"}}
    log = _Log()
    (result,) = _recognize(_adapter(vendor.url, log=log), tmp_path)
    assert result.segments[0].text == "Good morning." and result.language == "en"
    assert log.dispatched == [("127.0.0.1", 1, 1500)]
    (used,) = log.calls
    assert (used.cost_micros, used.currency, used.estimated) == (200, "EUR", False)


@pytest.mark.parametrize(("status", "error"), [(429, TransientStageError), (503, TransientStageError)])
def test_a_busy_vendor_is_retried(vendor: Vendor, tmp_path: Path, status: int, error: type[Exception]) -> None:
    vendor.status = status
    with pytest.raises(error):
        _recognize(_adapter(vendor.url), tmp_path)


def test_a_vendor_answer_too_large_fails_the_stage(vendor: Vendor, tmp_path: Path) -> None:
    vendor.answer = {**vendor.answer, "text": "x" * 10000}
    adapter = _adapter(vendor.url)
    adapter.transport = contract.Transport(adapter.transport.policy, max_response_bytes=4096)
    with pytest.raises(PermanentStageError) as caught:
        _recognize(adapter, tmp_path)
    assert caught.value.code == "remote_refused"


def test_a_refusing_vendor_fails_the_stage(vendor: Vendor, tmp_path: Path) -> None:
    vendor.status = 400
    with pytest.raises(PermanentStageError) as caught:
        _recognize(_adapter(vendor.url), tmp_path)
    assert caught.value.code == "remote_refused" and SECRET not in str(caught.value)


def test_the_secret_never_shows_in_a_repr() -> None:
    credential = contract.Credential(
        new_id(), "tenant", VENDOR, "https://api.example.com", None, contract.Secret(SECRET)
    )
    assert SECRET not in repr(credential) and SECRET not in str(credential.secret)
    import pickle

    with pytest.raises(TypeError):
        pickle.dumps(credential.secret)


def test_a_vendor_url_that_resolves_to_a_private_address_is_refused(
    vendor: Vendor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tenant's credential names a public host that resolves to a private address: the
    stage stops before the audit row, and nothing reaches the address."""
    monkeypatch.setattr(egress, "resolve", lambda host, port, timeout: [ipaddress.ip_address("10.20.30.40")])
    log = _Log()
    with pytest.raises(PermanentStageError) as caught:
        _recognize(_adapter("https://api.example.com/v1", scope="tenant", log=log), tmp_path)
    assert caught.value.code == "remote_unavailable"
    assert log.dispatched == [] and log.calls == []
    with pytest.raises(egress.EgressRefused):
        credentials.check_endpoint(
            "https://api.example.com/v1", credentials.endpoint_policy(_remote_settings(), "tenant")
        )


def _remote_settings() -> Any:
    from specivo_speech.core.settings_remote import RemoteEngineSettings

    return RemoteEngineSettings(REMOTE_ENGINES_ALLOW_CIDRS="10.0.0.0/8")


def test_a_tenant_credential_never_reaches_the_deployment_networks() -> None:
    settings = _remote_settings()
    assert credentials.endpoint_policy(settings, "tenant").allow == ()
    assert credentials.endpoint_policy(settings, "deployment").allow == (ipaddress.ip_network("10.0.0.0/8"),)
    with pytest.raises(egress.EgressRefused):
        credentials.check_endpoint("http://api.example.com/v1", credentials.endpoint_policy(settings, "tenant"))


# -- 5. the credentials API -----------------------------------------------------------------


def _public(monkeypatch: pytest.MonkeyPatch, address: str = "93.184.216.34") -> None:
    monkeypatch.setattr(egress, "resolve", lambda host, port, timeout: [ipaddress.ip_address(address)])


async def test_a_tenant_stores_lists_and_deletes_its_credential(
    client: AsyncClient,
    north: Tenant,
    south: Tenant,
    remote_catalogue: Catalogue,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    _public(monkeypatch)
    _allow_tenant(north, own=True)
    _remote_key(north)
    body = {"vendor": VENDOR, "secret": SECRET}  # the endpoint: the first one listed
    created = await client.post("/v1/vendor-credentials", headers=_headers(), json=body)
    assert created.status_code == 201, created.text
    shown = created.json()
    assert "secret" not in shown
    # the region is the operator's, from the listed endpoint
    assert (shown["vendor"], shown["scope"], shown["endpoint"], shown["region"]) == (
        VENDOR,
        "tenant",
        LISTED,
        "eu-west",
    )
    listed = (await client.get("/v1/vendor-credentials", headers=_headers())).json()
    assert [c["id"] for c in listed["data"]] == [shown["id"]]
    from tests.conftest import other_headers

    assert (await client.get("/v1/vendor-credentials", headers=other_headers())).json()["data"] == []
    gone = await client.delete(f"/v1/vendor-credentials/{shown['id']}", headers=other_headers())
    assert gone.status_code == 404
    # the stored secret is sealed to this tenant, vendor and endpoint, with its own key
    with guard.unguarded(), begin() as conn:
        (sealed,) = conn.execute(select(vendor_credentials_table(own=True).c.sealed_secret)).scalars()
    assert SECRET not in sealed
    assert credentials.unseal(_box(), sealed, north.id, VENDOR, LISTED) == SECRET
    from specivo_speech.core.secrets import SecretUnavailable

    for wrong in (
        (south.id, VENDOR, LISTED),
        (north.id, "another-vendor", LISTED),
        (north.id, VENDOR, "https://x.example"),
    ):
        with pytest.raises(SecretUnavailable):
            credentials.unseal(_box(), sealed, *wrong)
    with pytest.raises(SecretUnavailable):  # the key of webhook and fetch secrets does not open it
        box = secret_box(TEST_SECRET_KEY)
        assert box is not None
        credentials.unseal(box, sealed, north.id, VENDOR, LISTED)
    actions = [r["action"] for r in _rows(audit_log)]
    assert "vendor_credential.created" in actions
    assert (await client.delete(f"/v1/vendor-credentials/{shown['id']}", headers=_headers())).status_code == 204
    assert "vendor_credential.deleted" in [r["action"] for r in _rows(audit_log)]
    _never_shows_the_secret(caplog, shown, listed)


async def test_a_tenant_cannot_choose_where_audio_goes_or_its_region(
    client: AsyncClient, north: Tenant, remote_catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    _public(monkeypatch)
    _allow_tenant(north, own=True)
    _remote_key(north)
    body = {"vendor": VENDOR, "endpoint": "https://elsewhere.example.net/v1", "secret": SECRET}
    resp = await client.post("/v1/vendor-credentials", headers=_headers(), json=body)
    assert resp.status_code == 422 and resp.json()["error"]["fields"][0]["field"] == "endpoint"
    resp = await client.post(
        "/v1/vendor-credentials", headers=_headers(), json={**body, "endpoint": LISTED, "region": "x"}
    )
    assert resp.status_code == 422  # no region of its own: an unknown field
    resp = await client.post(
        "/v1/vendor-credentials", headers=_headers(), json={**body, "endpoint": "https://US.api.example.com/v1/"}
    )
    assert resp.status_code == 201 and resp.json()["region"] == "us-east"  # another listed one, normalised
    resp = await client.post("/v1/vendor-credentials", headers=_headers(), json={**body, "vendor": "another-vendor"})
    assert resp.status_code == 422  # no endpoint listed for that vendor


async def test_own_credentials_need_the_tenant_flag_and_a_remote_key(
    client: AsyncClient, north: Tenant, remote_catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    _public(monkeypatch)
    body = {"vendor": VENDOR, "secret": SECRET}
    _remote_key(north)
    resp = await client.post("/v1/vendor-credentials", headers=_headers(), json=body)
    assert resp.status_code == 403
    error = resp.json()["error"]
    assert error["code"] == "policy_forbids_remote" and error["details"]["level"] == "tenant"
    _allow_tenant(north, own=True)
    resp = await client.post("/v1/vendor-credentials", headers=auth_headers(), json=body)  # admin, not remote
    assert resp.status_code == 403 and resp.json()["error"]["details"]["level"] == "key"
    assert (await client.post("/v1/vendor-credentials", headers=_headers(), json=body)).status_code == 201


async def test_a_credential_endpoint_on_a_private_address_is_refused(
    client: AsyncClient, north: Tenant, remote_catalogue: Catalogue, monkeypatch: pytest.MonkeyPatch
) -> None:
    _public(monkeypatch, "192.168.1.10")
    _allow_tenant(north, own=True)
    _remote_key(north)
    body = {"vendor": VENDOR, "endpoint": LISTED, "secret": SECRET}
    resp = await client.post("/v1/vendor-credentials", headers=_headers(), json=body)
    assert resp.status_code == 422
    assert resp.json()["error"]["fields"][0]["field"] == "endpoint" and SECRET not in resp.text
    body["endpoint"] = "http://api.example.com/v1"
    resp = await client.post("/v1/vendor-credentials", headers=_headers(), json=body)
    assert resp.status_code == 422


async def test_credentials_need_the_admin_scope_and_a_secret_key(
    client: AsyncClient, north: Tenant, remote_catalogue: Catalogue, tmp_path: Path
) -> None:
    store_key(north, keygen_key("batch"), ["batch"], name="batch")
    body = {"vendor": VENDOR, "secret": SECRET}
    resp = await client.post(
        "/v1/vendor-credentials", headers={"Authorization": f"Bearer {keygen_key('batch')}"}, json=body
    )
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "insufficient_scope"
    from specivo_speech.api.main import app
    from specivo_speech.core.settings import get_settings

    _allow_tenant(north, own=True)
    _remote_key(north)
    no_key = get_test_settings(tmp_path).model_copy(update={"speech_secret_key": None})
    app.dependency_overrides[get_settings] = lambda: no_key
    resp = await client.post("/v1/vendor-credentials", headers=_headers(), json=body)
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "remote_engines_unavailable"


def keygen_key(name: str) -> str:
    from specivo_speech.core import keys as keygen

    return keygen.KEY_PREFIX + f"north-{name}-key-for-the-api-tests-00000"[:40]


async def test_concurrent_creates_of_one_vendor_never_collide(north: Tenant) -> None:
    import asyncio

    def put(n: int) -> uuid.UUID:
        return _own_credential(north, LISTED if n % 2 else "https://us.api.example.com/v1")

    found = await asyncio.gather(*(asyncio.to_thread(put, n) for n in range(6)))
    assert len(set(found)) == 6
    with begin() as conn:
        (row,) = vendor_credentials.list_own(conn, north.context)
    assert row.id in found and row.sealed_secret is None


def test_a_tenant_credential_wins_over_the_deployments_only_with_the_flag(north: Tenant) -> None:
    _deployment_credential("https://deployment.example.com/v1", region="us-east")
    _own_credential(north, LISTED)
    with begin() as conn:
        assert vendor_credentials.by_vendor(conn, north.context, own=False)[VENDOR].scope == "deployment"
        found = vendor_credentials.of_scope(conn, north.context, VENDOR, "tenant", sealed=True)
        assert found is not None and found.scope == "tenant" and found.sealed_secret is not None
        assert vendor_credentials.by_vendor(conn, north.context, own=True)[VENDOR].endpoint == LISTED
        found = vendor_credentials.of_scope(conn, north.context, VENDOR, "deployment")
        assert found is not None and found.scope == "deployment" and found.sealed_secret is None


def test_the_region_is_the_operators() -> None:
    from specivo_speech.api.v1.services.remote import Allowance
    from specivo_speech.store.rows import VendorCredentialRow

    endpoints = remote_policy.endpoints_of(REMOTE_ENTRY["options"])
    assert remote_policy.target_of("tenant", LISTED + "/", "us-east", endpoints) == remote_policy.Target(
        LISTED + "/", "eu-west"
    )
    assert remote_policy.target_of("tenant", "https://elsewhere.example.net", "eu-west", endpoints) is None
    own = remote_policy.target_of("deployment", "https://own.example.net", "us-east", endpoints)
    assert own is not None and own.region == "us-east"
    entry = ModelEntry.model_validate(REMOTE_ENTRY)
    policy = _policy(
        tenant_policy={"remote_vendors": [VENDOR], "remote_regions": ["us-east"], "remote_own_credentials": True}
    )

    def row(scope: str, endpoint: str, region: str | None) -> VendorCredentialRow:
        now = datetime.now(UTC)
        tenant_id = new_id() if scope == "tenant" else None
        return VendorCredentialRow(new_id(), tenant_id, VENDOR, None, endpoint, region, None, now, now)

    # a tenant's credential that declares us-east on the eu-west endpoint is still eu-west
    assert Allowance(policy, {VENDOR: row("tenant", LISTED, "us-east")}).refusal(entry) == "region"
    assert Allowance(policy, {VENDOR: row("tenant", "https://elsewhere.example.net", None)}).refusal(entry) == (
        "credential"
    )
    assert Allowance(policy, {VENDOR: row("deployment", "https://own.example.net", "us-east")}).refusal(entry) is None
    with pytest.raises(ValueError):
        ModelEntry.model_validate({**REMOTE_ENTRY, "options": {**REMOTE_ENTRY["options"], "endpoints": ["x"]}})


# -- 6. the command line --------------------------------------------------------------------


def test_the_remote_command(north: Tenant, worker_env: None, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from specivo_speech.cli.remote import main

    store_key(north, _key(), ["batch"], name="remote")
    with begin() as conn:
        prefix = keys.list_for_tenant(conn, north.context)[0].prefix
    assert main(["key", prefix, "on"]) == 0
    assert main(["tenant", "north", "--vendors", VENDOR, "--regions", "eu-west", "--own-credentials", "on"]) == 0
    monkeypatch.setenv("VENDOR_SECRET", SECRET)
    add = ["credentials", "add", "--vendor", VENDOR, "--endpoint", "http://127.0.0.1:9/v1", "--region", "eu-west"]
    assert main([*add, "--secret-env", "VENDOR_SECRET"]) == 0
    # a tenant's credential: no region of its own, and only an endpoint the catalogue lists
    assert main([*add, "--secret-env", "VENDOR_SECRET", "--tenant", "north"]) == 1
    tenant_add = ["credentials", "add", "--vendor", VENDOR, "--tenant", "north", "--secret-env", "VENDOR_SECRET"]
    assert main([*tenant_add, "--endpoint", "http://127.0.0.1:9/v1"]) == 1
    assert main(["credentials", "list"]) == 0
    assert main(["show", "north"]) == 0
    out = capsys.readouterr()
    assert SECRET not in out.out + out.err
    assert "eu-west" in out.out and "enabled" in out.out and "own credentials  on" in out.out
    with begin() as conn:
        own = tenants.get_own(conn, north.context)
        assert own is not None and own.policy["remote_vendors"] == [VENDOR]
        assert own.policy["remote_own_credentials"] is True
        auth = keys.find_by_hash(conn, keys_hash(_key()))
        assert auth is not None and auth.remote_allowed
        assert vendor_credentials.get_deployment(conn, VENDOR) is not None
    actions = [r["action"] for r in _rows(audit_log)]
    assert {"key.remote_changed", "tenant.settings_changed", "vendor_credential.created"} <= set(actions)
    assert main(["credentials", "remove", "--vendor", VENDOR]) == 0
    assert main(["tenant", "north", "--vendors", "none", "--regions", "any", "--own-credentials", "off"]) == 0
    with begin() as conn:
        own = tenants.get_own(conn, north.context)
        assert own is not None
        assert not {"remote_vendors", "remote_regions", "remote_own_credentials"} & set(own.policy)


def keys_hash(key: str) -> str:
    from specivo_speech.core import keys as keygen

    return keygen.hash_key(key)


# -- 7. the review's gaps: run-time re-checks, failed calls, answers, usage sums -------------


def _job_row(tenant: Tenant, job_id: str) -> Any:
    from specivo_speech.store.repos import jobs as job_repo

    with begin(tenant.context) as conn:
        row = job_repo.get(conn, tenant.context, uuid.UUID(job_id))
    assert row is not None
    return row


def _remote_prefix(tenant: Tenant) -> str:
    with begin() as conn:
        return next(k.prefix for k in keys.list_for_tenant(conn, tenant.context) if k.name == "remote")


async def _failed_with(client: AsyncClient, job_id: str, code: str) -> None:
    job = (await client.get(f"/v1/jobs/{job_id}", headers=auth_headers())).json()
    assert job["status"] == "failed" and job["error"]["code"] == code, job


@pytest.mark.parametrize("change", ["revoked", "remote_off", "not_frozen"])
async def test_the_key_is_checked_again_before_audio_leaves(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
    change: str,
) -> None:
    settings, job_id = await _submit_remote(client, north, tmp_path, vendor)
    with begin() as conn:
        if change == "revoked":
            assert keys.revoke_by_prefix(conn, _remote_prefix(north))
        elif change == "remote_off":
            assert keys.set_remote_allowed(conn, _remote_prefix(north), False)
    if change == "not_frozen":  # a job whose request lacks the key's permission at submit
        from sqlalchemy import update

        row = _job_row(north, job_id)
        request = {k: v for k, v in row.request.items() if k != "remote"}
        with guard.unguarded(), begin() as conn:
            conn.execute(update(jobs).where(jobs.c.id == row.id).values(request=request))
    _run_one(settings, remote_catalogue)
    await _failed_with(client, job_id, "policy_forbids_remote")
    assert vendor.calls == []


async def test_a_suspended_tenant_sends_nothing(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
) -> None:
    """Suspended after the submit: its queued job is not claimed, and a job already running
    is refused at its next check (tenant row and key both say so)."""
    from specivo_speech.core.settings import load_remote_settings
    from specivo_speech.workers import remote_job

    settings, job_id = await _submit_remote(client, north, tmp_path, vendor)
    row = _job_row(north, job_id)
    with begin() as conn:
        assert tenants.set_status(conn, north.id, "suspended")
        assert not keys.remote_still_allowed(conn, north.context, row.key_id)
    with pytest.raises(PermanentStageError, match="tenant"):
        remote_job.check_now(row, remote_catalogue.entries[REMOTE_ID], load_remote_settings())
    worker_id = helpers.register_inference_worker([*helpers.TEST_MODELS, REMOTE_ID])
    from specivo_speech.queue.config import QueueConfig

    config = QueueConfig(heartbeat_secs=0.05, lease_secs=30, backoff_secs=60, poll_secs=0.01, shutdown_grace_secs=5)
    worker = Worker(
        worker_id=worker_id, manager=RemoteHost(remote_catalogue), blobs=helpers.store_of(settings), config=config
    )
    worker.round(threading.Event())
    assert vendor.calls == []


async def test_a_change_while_chunks_are_sent_stops_the_next_one(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Dispatches``: the check before a stage run and during it, against the store."""
    from specivo_speech.core.settings import load_remote_settings
    from specivo_speech.workers import remote_job

    _, job_id = await _submit_remote(client, north, tmp_path, vendor)
    row = _job_row(north, job_id)
    entry = remote_catalogue.entries[REMOTE_ID]
    checked = remote_job.check_now(row, entry, load_remote_settings())
    assert checked.target.region is None and checked.row.scope == "deployment"
    credential = remote_job._credential(checked, load_remote_settings())
    log = remote_job.Dispatches(row, entry, credential, load_remote_settings)
    monkeypatch.setattr(transcriptions, "RECHECK_EVERY_CHUNKS", 1)
    adapter = transcriptions.AudioTranscriptionsRecognizer(
        entry, credential, remote_job.transport_of(load_remote_settings(), "deployment"), log
    )
    vendor.on_call = lambda n: _allow_tenant(north, vendors=[]) if n == 1 else None
    path = tmp_path / "audio.flac"
    path.write_bytes(_flac(3000))
    chunks = [Chunk(0, 0, 1500, language="en"), Chunk(1, 1500, 3000, language="en")]
    from specivo_speech.stages.types import RecognizeOptions

    results = adapter.recognize(AudioRef(path=path, duration_ms=3000), chunks, RecognizeOptions(), ctx=CTX)
    assert next(results).chunk_index == 0
    with pytest.raises(PermanentStageError) as caught:
        next(results)
    assert caught.value.code == "policy_forbids_remote"
    assert len(vendor.calls) == 1
    # a replaced credential stops it too (the next attempt's check)
    _allow_tenant(north)
    log.recheck()
    _deployment_credential(vendor.url)
    with pytest.raises(PermanentStageError, match="credential") as caught:
        log.dispatching(adapter.describe(), REMOTE_ID, 1, 1500)
    assert caught.value.code == "policy_forbids_remote"
    # and so does one that is deleted
    with begin() as conn:
        assert vendor_credentials.delete_deployment(conn, VENDOR)
    with pytest.raises(PermanentStageError, match="credential") as caught:
        log.recheck()
    assert caught.value.code == "policy_forbids_remote"


async def test_the_worker_names_the_credential_before_the_region(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
) -> None:
    from specivo_speech.core.settings import load_remote_settings
    from specivo_speech.workers import remote_job

    _, job_id = await _submit_remote(client, north, tmp_path, vendor)
    row = _job_row(north, job_id)
    _allow_tenant(north, regions=["eu-west"])
    with begin() as conn:
        assert vendor_credentials.delete_deployment(conn, VENDOR)
    with pytest.raises(PermanentStageError, match="credential"):  # remote_unavailable
        remote_job.check_now(row, remote_catalogue.entries[REMOTE_ID], load_remote_settings())


# -- 8. the credential recorded at submit ------------------------------------------------------

OTHER_LISTED = "https://us.api.example.com/v1"


async def _submit_with_own(
    client: AsyncClient, north: Tenant, tmp_path: Path, vendor: Vendor
) -> tuple[Settings, str, uuid.UUID]:
    """A job submitted while the tenant has a credential of its own, next to a deployment
    credential that would reach the fake vendor."""
    _allow_tenant(north, own=True)
    own_id = _own_credential(north, LISTED)
    settings, job_id = await _submit_remote(client, north, tmp_path, vendor, own=True)
    return settings, job_id, own_id


def _recorded(tenant: Tenant, job_id: str) -> Any:
    return _job_row(tenant, job_id).request["remote"].get("credentials")


def _change_grant(tenant: Tenant, job_id: str, grant: dict[str, Any]) -> None:
    from sqlalchemy import update

    row = _job_row(tenant, job_id)
    with guard.unguarded(), begin() as conn:
        conn.execute(update(jobs).where(jobs.c.id == row.id).values(request={**row.request, "remote": grant}))


async def test_the_submit_records_the_credential_the_job_will_use(
    client: AsyncClient, north: Tenant, remote_worker: None, tmp_path: Path, vendor: Vendor
) -> None:
    _, job_id, own_id = await _submit_with_own(client, north, tmp_path, vendor)
    assert _recorded(north, job_id) == {VENDOR: {"scope": "tenant", "id": str(own_id), "endpoint": LISTED}}
    # only for the worker: the API does not show where a credential sends
    shown = (await client.get(f"/v1/jobs/{job_id}", headers=_headers())).json()
    assert "remote" not in shown["request"] and LISTED not in json.dumps(shown)
    # a plan without a remote model records none
    file_id = await _upload(client, _headers())
    body = {**_transcription(file_id), "models": {"recognition": "whisper-small"}}
    resp = await client.post("/v1/transcriptions", headers=_headers(), json=body)
    assert resp.status_code == 202, resp.text
    assert _recorded(north, resp.json()["id"]) is None


@pytest.mark.parametrize("change", ["deleted", "not allowed", "other endpoint", "no record"])
async def test_a_waiting_job_never_moves_from_the_tenants_credential_to_another(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
    change: str,
) -> None:
    settings, job_id, own_id = await _submit_with_own(client, north, tmp_path, vendor)
    if change == "deleted":
        with begin() as conn:
            assert vendor_credentials.delete_own(conn, north.context, own_id) is not None
    elif change == "not allowed":
        _allow_tenant(north, own=False)
    elif change == "other endpoint":
        _own_credential(north, OTHER_LISTED)
    else:
        _change_grant(north, job_id, {"key_allowed": True})
    _run_one(settings, remote_catalogue)
    await _failed_with(client, job_id, "remote_unavailable")
    assert vendor.calls == []
    assert not [r for r in _rows(audit_log) if r["action"] == "remote.dispatched"]


async def test_a_rotated_key_of_the_same_endpoint_serves_the_waiting_jobs(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
) -> None:
    from specivo_speech.core.settings import load_remote_settings
    from specivo_speech.workers import remote_job

    _, job_id, own_id = await _submit_with_own(client, north, tmp_path, vendor)
    rotated = _own_credential(north, LISTED)
    entry = remote_catalogue.entries[REMOTE_ID]
    checked = remote_job.check_now(_job_row(north, job_id), entry, load_remote_settings())
    assert (checked.row.id, checked.row.scope) == (rotated, "tenant") and rotated != own_id


@pytest.mark.parametrize("change", ["own added", "rotated", "deleted", "other endpoint"])
async def test_a_waiting_job_keeps_the_deployments_credential(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
    change: str,
) -> None:
    settings, job_id = await _submit_remote(client, north, tmp_path, vendor)
    if change == "own added":
        _allow_tenant(north, own=True)
        _own_credential(north, LISTED)
    elif change == "rotated":
        _deployment_credential(vendor.url)
    elif change == "other endpoint":
        _deployment_credential(LISTED)
    else:
        _allow_tenant(north, own=True)
        _own_credential(north, LISTED)  # not used instead
        with begin() as conn:
            assert vendor_credentials.delete_deployment(conn, VENDOR)
    _run_one(settings, remote_catalogue)
    if change in ("own added", "rotated"):
        job = (await client.get(f"/v1/jobs/{job_id}", headers=_headers())).json()
        assert job["status"] == "succeeded", job
        (dispatched,) = [r for r in _rows(audit_log) if r["action"] == "remote.dispatched"]
        assert dispatched["details"]["credential_scope"] == "deployment" and len(vendor.calls) == 1
    else:
        await _failed_with(client, job_id, "remote_unavailable")
        assert vendor.calls == []


async def test_a_retry_and_a_replay_keep_the_recorded_credential(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
) -> None:
    settings, job_id, own_id = await _submit_with_own(client, north, tmp_path, vendor)
    headers = {**_headers(), "Idempotency-Key": "remote-1"}
    body = _transcription(str(_job_row(north, job_id).input_file_id))
    first = await client.post("/v1/transcriptions", headers=headers, json=body)
    assert first.status_code == 202, first.text
    recorded = _recorded(north, job_id)
    with begin() as conn:
        assert vendor_credentials.delete_own(conn, north.context, own_id) is not None
    again = await client.post("/v1/transcriptions", headers=headers, json=body)
    assert again.json()["id"] == first.json()["id"] and _recorded(north, again.json()["id"]) == recorded
    _run_one(settings, remote_catalogue)
    await _failed_with(client, job_id, "remote_unavailable")
    assert (await client.post(f"/v1/jobs/{job_id}/retry", headers=_headers())).status_code == 200
    assert _recorded(north, job_id) == recorded
    _run_one(settings, remote_catalogue)
    _run_one(settings, remote_catalogue)
    await _failed_with(client, job_id, "remote_unavailable")
    await _failed_with(client, again.json()["id"], "remote_unavailable")
    assert vendor.calls == []
    # a new submit plans with what there is now
    resp = await client.post("/v1/transcriptions", headers=_headers(), json=body)
    assert _recorded(north, resp.json()["id"])[VENDOR]["scope"] == "deployment"


async def test_a_failed_call_after_sending_is_recorded_and_usage_counts_audio_once(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
) -> None:
    vendor.status = 400
    settings, job_id = await _submit_remote(client, north, tmp_path, vendor)
    _run_one(settings, remote_catalogue)
    await _failed_with(client, job_id, "remote_refused")
    (call,) = [r for r in _rows(usage_records) if r["kind"] == usage.REMOTE_CALL]
    assert call["call_failed"] and call["audio_ms"] == 1500 and call["cost_micros"] is None
    assert call["vendor_request_id"] == "req-0001" and call["bytes_out"] > 0


async def test_usage_sums_count_a_remote_jobs_audio_once(
    client: AsyncClient,
    north: Tenant,
    remote_worker: None,
    remote_catalogue: Catalogue,
    tmp_path: Path,
    vendor: Vendor,
    worker_env: None,
) -> None:
    settings, job_id = await _submit_remote(client, north, tmp_path, vendor)
    _run_one(settings, remote_catalogue)
    rows = {r["kind"]: r for r in _rows(usage_records)}
    transcription = rows["transcription"]["audio_ms"]
    resp = await client.get("/v1/usage", headers=_headers(), params={"group_by": "day"})
    assert resp.status_code == 200, resp.text
    assert sum(r["audio_ms"] for r in resp.json()["data"]) == transcription
    resp = await client.get("/v1/usage", headers=_headers(), params={"group_by": "kind"})
    by_kind = {r["kind"]: r["audio_ms"] for r in resp.json()["data"]}
    assert by_kind[usage.REMOTE_CALL] == 1500 and by_kind["transcription"] == transcription


def test_the_adapter_records_a_call_that_failed_after_sending(vendor: Vendor, tmp_path: Path) -> None:
    for status, raw in ((503, None), (400, None), (200, b"not json"), (200, b'{"text": "a", "duration": NaN}')):
        vendor.status, vendor.raw = status, raw
        log = _Log()
        with pytest.raises((PermanentStageError, TransientStageError)):
            _recognize(_adapter(vendor.url, log=log), tmp_path)
        (used,) = log.calls
        assert used.failed and used.billable_ms == 1500 and used.cost_micros is None and used.bytes_sent > 0


def test_any_failure_after_sending_is_recorded(vendor: Vendor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: Any) -> Any:
        raise ValueError("an unexpected failure while reading the answer")

    monkeypatch.setattr(egress, "_read_reply", broken)
    log = _Log()
    with pytest.raises(TransientStageError):
        _recognize(_adapter(vendor.url, log=log), tmp_path)
    (used,) = log.calls
    assert used.failed and used.bytes_sent > 0


def test_a_call_that_never_connected_is_not_recorded(tmp_path: Path) -> None:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]  # closed again: nothing listens
    log = _Log()
    with pytest.raises(TransientStageError):
        _recognize(_adapter(f"http://127.0.0.1:{port}/v1", log=log), tmp_path)
    assert log.calls == [] and log.dispatched == [("127.0.0.1", 1, 1500)]


@pytest.mark.parametrize(
    "raw",
    [
        b'{"text": "a", "duration": Infinity}',
        b'{"text": "a", "segments": [{"start": -Infinity, "end": 1, "text": "a"}]}',
        b"[" * 100_000 + b"]" * 100_000,
        b'{"text": "a", "duration": 1e999}',
    ],
)
def test_answers_that_are_not_finite_json_are_refused(vendor: Vendor, tmp_path: Path, raw: bytes) -> None:
    vendor.raw = raw
    with pytest.raises(PermanentStageError) as caught:
        _recognize(_adapter(vendor.url), tmp_path)
    assert caught.value.code == "remote_refused"


def test_the_vendors_figures_are_bounded(vendor: Vendor, tmp_path: Path) -> None:
    vendor.answer = {**vendor.answer, "duration": 86_000, "usage": {"cost": 1e12, "currency": "EUR"}}
    log = _Log()
    _recognize(_adapter(vendor.url, log=log), tmp_path)
    (used,) = log.calls
    assert used.billable_ms == 1650  # at most 1.1 times the chunk
    assert (used.currency, used.estimated) == ("USD", True)  # the vendor's cost not believed: the estimate


def test_the_language_goes_in_the_form(vendor: Vendor, tmp_path: Path) -> None:
    _recognize(_adapter(vendor.url), tmp_path)
    (call,) = vendor.calls
    assert b'name="language"\r\n\r\nen\r\n' in call["body"]


def test_a_long_run_is_checked_again_between_chunks(
    vendor: Vendor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transcriptions, "RECHECK_EVERY_CHUNKS", 2)
    path = tmp_path / "audio.flac"
    path.write_bytes(_flac(6000))
    chunks = [Chunk(i, i * 1500, (i + 1) * 1500, language="en") for i in range(4)]
    log = _Log(refuse_after=0)
    from specivo_speech.stages.types import RecognizeOptions

    adapter = _adapter(vendor.url, log=log)
    with pytest.raises(PermanentStageError):
        list(adapter.recognize(AudioRef(path=path, duration_ms=6000), chunks, RecognizeOptions(), ctx=CTX))
    assert len(vendor.calls) == 2 and log.rechecks == 1


def test_a_transient_failure_resends_only_the_missing_chunks(vendor: Vendor, tmp_path: Path) -> None:
    from specivo_speech.pipeline import drivers
    from specivo_speech.pipeline.state import PipelineState

    vendor.statuses = [200, 503]
    path = tmp_path / "audio.flac"
    path.write_bytes(_flac(3000))
    chunks = (Chunk(0, 0, 1500, language="en"), Chunk(1, 1500, 3000, language="en"))
    state = PipelineState(audio=AudioRef(path=path, duration_ms=3000), chunks=chunks)
    routes = [drivers.Route(_adapter(vendor.url), model_id=REMOTE_ID)]
    carry = drivers.Carry()
    with pytest.raises(TransientStageError):
        drivers._recognition(routes, None, state, CTX, carry)
    result = drivers._recognition(routes, None, state, CTX, carry)  # the runner's next try
    assert [r.chunk_index for r in result] == [0, 1]
    assert len(vendor.calls) == 3  # chunk 0, chunk 1 (503), chunk 1 again


def test_a_remote_route_is_opened_only_when_used() -> None:
    from types import SimpleNamespace

    from specivo_speech.workers import remote_job

    entry = ModelEntry.model_validate(REMOTE_ENTRY)
    pool = SimpleNamespace(catalogue=Catalogue(entries={entry.id: entry}), remote=(entry.id,))
    plan: Any = SimpleNamespace(recognizers=lambda: [entry.id])
    job: Any = SimpleNamespace(tenant_id=new_id())

    def no_settings() -> Any:
        raise AssertionError("a route not used reads no settings and no credential")

    bound = remote_job.bind(job, plan, pool, no_settings)
    assert bound.recognizer_capabilities(entry.id).max_chunk_ms == transcriptions.DEFAULT_MAX_CHUNK_MS
    info = bound.adapter(None, entry.id).info()
    assert (info.location, dict(info.extra)["vendor"]) == ("remote", VENDOR)
    assert list(bound.adapter(None, entry.id).recognize(None, [], None, ctx=CTX)) == []


def test_max_bytes_shortens_the_chunks() -> None:
    entry = ModelEntry.model_validate(
        {**REMOTE_ENTRY, "options": {**REMOTE_ENTRY["options"], "max_bytes": 64 * 1024 + 32 * 60_000}}
    )
    assert transcriptions.capabilities_of(entry).max_chunk_ms == 60_000


def test_the_daemon_offers_no_remote_model_with_the_switch_unset(remote_catalogue: Catalogue) -> None:
    from specivo_speech.core.settings_remote import RemoteEngineSettings
    from specivo_speech.workers.daemon_main import _remote_models

    assert _remote_models(RemoteEngineSettings(), remote_catalogue) == ()  # ty: ignore[invalid-argument-type]
    assert _remote_models(RemoteEngineSettings(REMOTE_ENGINES_ENABLED=True), remote_catalogue) == (REMOTE_ID,)  # ty: ignore[invalid-argument-type]


async def test_an_unpinned_request_with_defaults_is_planned_locally(
    client: AsyncClient, north: Tenant, remote_worker: None, tmp_path: Path, vendor: Vendor
) -> None:
    """The remote model would rank first (no cost here), but no level allows it."""
    from specivo_speech.api.main import app
    from specivo_speech.core.settings import get_settings

    app.dependency_overrides[get_settings] = lambda: _api_settings(tmp_path, enabled=False)
    _deployment_credential(vendor.url)
    file_id = await _upload(client, auth_headers())
    body = {**_transcription(file_id), "models": None}
    resp = await client.post("/v1/transcriptions", headers=auth_headers(), json=body)
    assert resp.status_code == 202, resp.text
    assert resp.json()["request"]["transcription"]["models"]["recognition"] != REMOTE_ID

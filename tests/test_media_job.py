"""The prepare stage: a transcription job through the media pool, then the inference pool.

Files go in through the API; the workers run in this process (a media worker with the
real ffmpeg, an inference worker with a fake model manager that checks it gets the
recognition audio).
"""

from __future__ import annotations

import threading
import uuid
from pathlib import Path

import pytest
import soundfile
from httpx import AsyncClient

from specivo_speech.blob.base import BlobStore
from specivo_speech.core.errors import MEDIA_REFUSALS
from specivo_speech.core.ids import new_id
from specivo_speech.core.tenant import TenantContext
from specivo_speech.media.policy import MediaPolicy
from specivo_speech.queue.config import QueueConfig
from specivo_speech.store.engine import begin
from specivo_speech.store.repos import files, job_events, jobs, workers
from specivo_speech.workers.daemon import Worker
from tests import helpers, media_samples
from tests.conftest import Tenant, auth_headers
from tests.v1 import transcribe, upload


class RecognitionOnlyManager:
    """A model manager that accepts nothing but the recognition audio."""

    def __init__(self) -> None:
        self.seen: list[tuple[int, int, str]] = []
        self._device, self._compute_type = "cpu", "int8"

    def ensure(self, model_id: str):
        from specivo_speech.registry import model_registry as reg

        return reg.get(model_id)

    def transcribe(self, model_id, filepath, language, diarize_method) -> dict:
        info = soundfile.info(str(filepath))
        self.seen.append((info.samplerate, info.channels, info.format))
        return {
            "result": {"segments": [{"start": 0.0, "end": 1.5, "text": " Good morning."}]},
            "detected_language": "en",
            "model_name": model_id,
            "duration_secs": info.duration,
        }

    def current_id(self) -> str | None:
        return None

    def release(self) -> None:
        pass


def _worker(store: BlobStore, pools: tuple[str, ...], manager=None, policy: MediaPolicy | None = None) -> Worker:
    worker_id = new_id()
    with begin() as conn:
        workers.register(conn, workers.NewWorker(id=worker_id, kind=pools[0], host="node-1", version="0.1.0"))
    config = QueueConfig(
        pools=pools, heartbeat_secs=0.05, lease_secs=30, backoff_secs=60, poll_secs=0.01, shutdown_grace_secs=5
    )
    return Worker(
        worker_id=worker_id, manager=manager, blobs=store, config=config, media_policy=policy or MediaPolicy()
    )


def _job(tenant: Tenant, job_id: str):
    with begin() as conn:
        return jobs.get(conn, tenant.context, uuid.UUID(job_id))


def _kinds(tenant: Tenant, job_id: str) -> list[str]:
    with begin() as conn:
        return [e.kind for e in job_events.list_for_job(conn, tenant.context, uuid.UUID(job_id))]


async def _submit(client: AsyncClient, content: bytes, name: str = "clip.mp4", retention: str = "keep") -> tuple:
    file = await upload(client, content, part_name=name)
    resp = await transcribe(client, file["id"], language="en", retention={"source": retention})
    assert resp.status_code == 202, resp.text
    return file["id"], resp.json()["id"]


async def test_a_video_becomes_recognition_audio_and_then_a_transcript(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    file_id, job_id = await _submit(client, media_samples.video(tmp_path / "clip.mp4").read_bytes())
    assert _job(north, job_id).pool == "media"
    # an inference worker finds nothing to do
    assert not _worker(store, ("inference",), RecognitionOnlyManager()).round(threading.Event())

    media = _worker(store, ("media",))
    assert media.round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.pool, job.stage, job.claimed_by, job.attempts) == ("queued", "inference", None, None, 0)
    assert {"claimed", "preparing", "prepared", "handed_over"} <= set(_kinds(north, job_id))

    manager = RecognitionOnlyManager()
    assert _worker(store, ("inference",), manager).round(threading.Event())
    job = _job(north, job_id)
    assert job.status == "succeeded", job.error
    assert manager.seen == [(16000, 1, "FLAC")]
    assert abs(job.result["duration_secs"] - 2.0) < 0.1

    # the API shows the probe on the upload, and the recognition audio as a file of its own
    resp = await client.get(f"/v1/files/{file_id}", headers=auth_headers())
    source = resp.json()
    assert source["media"]["has_video"] and source["media"]["audio_streams"][0]["codec"] == "aac"
    with begin() as conn:
        copy = files.recognition_copy(conn, north.context, uuid.UUID(file_id))
    assert copy is not None
    resp = await client.get(f"/v1/files/{copy.id}", headers=auth_headers())
    derived = resp.json()
    assert (derived["role"], derived["derived_from"], derived["status"]) == ("recognition", file_id, "ready")
    assert derived["media"]["audio_streams"][0] == {
        "index": 0, "codec": "flac", "sample_rate": 16000, "channels": 1, "duration_ms": derived["media"]["duration_ms"]
    }  # fmt: skip
    assert (copy.blob_key or "").startswith(f"t/{north.id}/")
    assert store.scratch_dir is None or list(store.scratch_dir.iterdir()) == []

    # deleting the upload deletes its recognition audio
    assert (await client.delete(f"/v1/files/{file_id}", headers=auth_headers())).status_code == 204
    with begin() as conn:
        gone = files.get(conn, north.context, copy.id)
    assert gone is not None and gone.status == "deleted"
    assert [i.key for i in store.list(f"t/{north.id}/") if "/files/" in i.key] == []


async def test_a_second_job_of_the_same_file_skips_the_media_pool(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    store = helpers.store_of(test_settings)
    file_id, _ = await _submit(client, media_samples.tone(tmp_path / "t.wav", secs=1).read_bytes(), "t.wav")
    _worker(store, ("media",)).round(threading.Event())
    _worker(store, ("inference",), RecognitionOnlyManager()).round(threading.Event())
    resp = await transcribe(client, file_id, language="en")
    assert _job(north, resp.json()["id"]).pool == "inference"


async def test_an_inference_worker_hands_a_job_without_audio_to_the_media_pool(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    """A job that reached the inference pool without recognition audio (its copy deleted
    meanwhile) goes back to the media pool; nothing is spent."""
    store = helpers.store_of(test_settings)
    _, job_id = await _submit(client, media_samples.tone(tmp_path / "t.wav").read_bytes(), "t.wav")
    with begin() as conn:
        jobs_row = jobs.get(conn, north.context, uuid.UUID(job_id))
    assert jobs_row is not None
    helpers.move_to_pool(north, jobs_row.id, "inference")
    manager = RecognitionOnlyManager()
    assert _worker(store, ("inference",), manager).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.pool, job.attempts, manager.seen) == ("queued", "media", 0, [])


# -- hostile samples through the API and a media worker ----------------------------------------


def _outside(directory: Path) -> Path:
    return media_samples.tone(directory / "outside-scratch.wav")


HOSTILE = {
    "hls playlist": (lambda d: media_samples.hls_playlist(d / "list.m3u8", _outside(d)), "format_not_allowed"),
    "concat script": (lambda d: media_samples.concat_script(d / "list.txt", _outside(d)), "format_not_allowed"),
    "truncated mp4": (
        lambda d: media_samples.truncated(media_samples.video(d / "v.mp4"), d / "t.mp4"),
        "unsupported_input",
    ),
    "video without audio": (lambda d: media_samples.video_without_audio(d / "silent.mp4"), "no_audio_stream"),
    "huge claimed duration": (
        lambda d: media_samples.claiming_duration(d / "long.mkv", claimed_secs=100 * 3600),
        "duration_too_long",
    ),
    "name lies about the container": (
        lambda d: media_samples.hls_playlist(d / "voice.mp3", _outside(d)),
        "format_not_allowed",
    ),
    "oversized": (lambda d: media_samples.tone(d / "big.wav", secs=3), "file_too_large"),
}


@pytest.mark.parametrize("name", list(HOSTILE))
async def test_hostile_files_fail_with_a_fixed_code_and_leave_nothing(
    name: str, client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    make, code = HOSTILE[name]
    sample = make(tmp_path)
    store = helpers.store_of(test_settings)
    file_id, job_id = await _submit(client, sample.read_bytes(), sample.name)
    before = sorted(i.key for i in store.list("t/"))
    _worker(store, ("media",), policy=MediaPolicy(max_input_bytes=100_000)).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.attempts) == ("failed", 1)
    assert job.error == {"code": code, "message": MEDIA_REFUSALS[code], "retryable": False}
    resp = await client.get(f"/v1/jobs/{job_id}", headers=auth_headers())
    assert resp.json()["error"]["code"] == code
    assert sorted(i.key for i in store.list("t/")) == before, "no partial output"
    with begin() as conn:
        assert files.derived_copies(conn, north.context, uuid.UUID(file_id)) == []
    assert store.scratch_dir is None or list(store.scratch_dir.iterdir()) == []


async def test_a_cancel_stops_the_conversion(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo_speech.media import presets

    template = presets._template
    monkeypatch.setattr(presets, "_template", lambda *a: ["-re", *template(*a)])  # 30 s at its own pace
    store = helpers.store_of(test_settings)
    _, job_id = await _submit(client, media_samples.tone(tmp_path / "t.wav", secs=30).read_bytes(), "t.wav")
    worker = _worker(store, ("media",))

    def cancel_soon() -> None:
        for _ in range(200):
            if "preparing" in _kinds(north, job_id):
                break
            threading.Event().wait(0.02)
        threading.Event().wait(0.3)
        with begin() as conn:
            jobs.cancel(conn, north.context, uuid.UUID(job_id))

    threading.Thread(target=cancel_soon).start()
    assert worker.round(threading.Event())
    job = _job(north, job_id)
    assert job.status == "cancelled"
    assert [i.key for i in store.list("t/") if f"/files/{job.input_file_id}/" in i.key] != []  # the upload stays
    with begin() as conn:
        assert files.recognition_copy(conn, north.context, job.input_file_id) is None


def test_hand_over_is_only_for_the_claiming_worker(north: Tenant, tmp_path: Path) -> None:
    with begin() as conn:
        file = files.create(
            conn, north.context, files.NewFile(id=new_id(), blob_key=f"t/{north.id}/x", size=1, sha256="0" * 64)
        )
        jobs.create(conn, north.context, jobs.NewJob(id=new_id(), request={}, input_file_id=file.id, pool="media"))
    job = helpers.claim(pools=("media",))
    tenant = TenantContext(job.tenant_id)
    with begin() as conn:
        assert jobs.hand_over(conn, tenant, job.id, worker_id=new_id(), pool="inference") is None
        back = jobs.hand_over(conn, tenant, job.id, worker_id=helpers.WORKER, pool="inference")
    assert back is not None and (back.status, back.pool) == ("queued", "inference")
    again = helpers.claim(pools=("inference",))
    with begin() as conn:
        jobs.cancel(conn, tenant, again.id)
        back = jobs.hand_over(conn, tenant, again.id, worker_id=helpers.WORKER, pool="media")
    assert back is not None and back.status == "cancelled"


# -- copies, deletes and hand-overs -------------------------------------------------------------


async def test_two_jobs_on_one_file_share_one_copy_and_delete_it_with_the_source(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both jobs are prepared (the second as if it had started before the first stored its
    copy): the second uses the first's copy. Each asks for delete_on_success; the source
    and its copy go only when the last of them succeeds."""
    from specivo_speech.workers import media_job

    store = helpers.store_of(test_settings)
    content = media_samples.tone(tmp_path / "t.wav", secs=1).read_bytes()
    file_id, first = await _submit(client, content, "t.wav", retention="delete_on_success")
    resp = await transcribe(client, file_id, language="en", retention={"source": "delete_on_success"})
    second = resp.json()["id"]
    assert _job(north, second).pool == "media"
    monkeypatch.setattr(media_job, "_already_prepared", lambda *a: None)  # both run the tools
    for _ in range(2):
        assert _worker(store, ("media",)).round(threading.Event())
    with begin() as conn:
        copies = files.derived_copies(conn, north.context, uuid.UUID(file_id))
    assert len(copies) == 1
    assert len([i for i in store.list(f"t/{north.id}/") if "/files/" in i.key]) == 2  # upload + one copy

    inference = _worker(store, ("inference",), RecognitionOnlyManager())
    assert inference.round(threading.Event())
    with begin() as conn:
        source = files.get(conn, north.context, uuid.UUID(file_id))
    assert source is not None and source.status == "ready"  # the other job still reads it
    assert inference.round(threading.Event())
    assert {_job(north, first).status, _job(north, second).status} == {"succeeded"}
    with begin() as conn:
        source = files.get(conn, north.context, uuid.UUID(file_id))
        copy = files.get(conn, north.context, copies[0].id)
    assert source is not None and copy is not None and (source.status, copy.status) == ("deleted", "deleted")
    assert [i.key for i in store.list(f"t/{north.id}/") if "/files/" in i.key] == []


async def test_a_source_deleted_while_it_is_prepared_leaves_no_copy(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo_speech.workers import media_job

    store = helpers.store_of(test_settings)
    file_id, job_id = await _submit(client, media_samples.tone(tmp_path / "t.wav", secs=1).read_bytes(), "t.wav")
    real = media_job.prepare_recognition

    def deleted_meanwhile(*args, **kwargs):
        prepared = real(*args, **kwargs)
        with begin() as conn:
            files.mark_deleted(conn, north.context, uuid.UUID(file_id))
        return prepared

    monkeypatch.setattr(media_job, "prepare_recognition", deleted_meanwhile)
    before = sorted(i.key for i in store.list("t/"))
    assert _worker(store, ("media",)).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.error["code"]) == ("failed", "source_missing")
    with begin() as conn:
        assert files.derived_copies(conn, north.context, uuid.UUID(file_id)) == []
    assert sorted(i.key for i in store.list("t/")) == before, "the converted audio is not kept"


async def test_recognition_audio_as_input_goes_straight_to_inference(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path
) -> None:
    """A copy is listed in GET /v1/files, so a client may transcribe it: it is its own
    recognition audio (no copy of a copy)."""
    store = helpers.store_of(test_settings)
    file_id, _ = await _submit(client, media_samples.tone(tmp_path / "t.wav", secs=1).read_bytes(), "t.wav")
    assert _worker(store, ("media",)).round(threading.Event())
    with begin() as conn:
        copy = files.recognition_copy(conn, north.context, uuid.UUID(file_id))
        source = files.get(conn, north.context, uuid.UUID(file_id))
    assert copy is not None and source is not None and copy.expires_at == source.expires_at
    resp = await transcribe(client, str(copy.id), language="en")
    job_id = resp.json()["id"]
    assert _job(north, job_id).pool == "inference"
    manager = RecognitionOnlyManager()
    inference = _worker(store, ("inference",), manager)
    for _ in range(2):  # the upload's own job, then this one
        assert inference.round(threading.Event())
    assert _job(north, job_id).status == "succeeded" and manager.seen == [(16000, 1, "FLAC")] * 2
    assert "preparing" not in _kinds(north, job_id)
    with begin() as conn:
        assert files.derived_copies(conn, north.context, copy.id) == []


def test_a_job_moved_between_pools_too_often_fails(north: Tenant) -> None:
    from specivo_speech.core import pools

    with begin() as conn:
        file = files.create(
            conn, north.context, files.NewFile(id=new_id(), blob_key=f"t/{north.id}/x", size=1, sha256="0" * 64)
        )
        jobs.create(conn, north.context, jobs.NewJob(id=new_id(), request={}, input_file_id=file.id))
    pool = "media"
    for _ in range(pools.MAX_HANDOVERS):
        job = helpers.claim(pools=(pool,))
        pool = "inference" if pool == "media" else "media"
        with begin() as conn:
            assert jobs.hand_over(conn, north.context, job.id, worker_id=helpers.WORKER, pool=pool) is not None
    job = helpers.claim(pools=(pool,))
    assert job.handovers == pools.MAX_HANDOVERS
    from specivo_speech.core.errors import HandOverLimit
    from specivo_speech.queue import claims
    from specivo_speech.queue.failures import client_error

    with begin() as conn, pytest.raises(HandOverLimit) as info:
        claims.hand_over(job, helpers.WORKER, "inference", conn)
    assert client_error(info.value)["code"] == "handover_limit"


async def test_a_crashed_tool_fails_the_job_at_once_with_a_warning(
    client: AsyncClient,
    north: Tenant,
    test_settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import signal

    from specivo_speech.media import runner

    real = runner._Run._judge

    def crashed(self, killed, result):  # the decoder died of SIGSEGV
        if killed is None and result.returncode == 0 and "-codec_whitelist" in " ".join(self.argv):
            result = runner.ToolResult(-signal.SIGSEGV, b"", "", result.seconds)
        return real(self, killed, result)

    monkeypatch.setattr(runner._Run, "_judge", crashed)
    store = helpers.store_of(test_settings)
    file_id, job_id = await _submit(client, media_samples.tone(tmp_path / "t.wav", secs=1).read_bytes(), "t.wav")
    with caplog.at_level("WARNING", logger="daemon.media"):
        assert _worker(store, ("media",)).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.attempts, job.error["code"]) == ("failed", 1, "unsupported_input")
    warning = [r for r in caplog.records if r.levelname == "WARNING" and "crashed" in r.getMessage()]
    assert len(warning) == 1 and str(job.id) in warning[0].getMessage() and file_id in warning[0].getMessage()
    assert "t.wav" not in warning[0].getMessage()


async def test_a_tool_killed_from_outside_is_retried_once_then_media_failed(
    client: AsyncClient, north: Tenant, test_settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal

    from specivo_speech.media import runner

    real = runner._Run._judge

    def killed_outside(self, killed, result):
        if killed is None:
            result = runner.ToolResult(-signal.SIGKILL, b"", "", result.seconds, cpu_secs=0.01)
        return real(self, killed, result)

    monkeypatch.setattr(runner._Run, "_judge", killed_outside)
    store = helpers.store_of(test_settings)
    _, job_id = await _submit(client, media_samples.tone(tmp_path / "t.wav", secs=1).read_bytes(), "t.wav")
    assert _worker(store, ("media",)).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.attempts, job.error["code"], job.error["retryable"]) == (
        "queued",
        1,
        "media_failed",
        True,
    )
    helpers.make_due(north, job.id)
    assert _worker(store, ("media",)).round(threading.Event())
    job = _job(north, job_id)
    assert (job.status, job.attempts) == ("failed", 2)
    assert job.error == {"code": "media_failed", "message": MEDIA_REFUSALS["media_failed"], "retryable": False}

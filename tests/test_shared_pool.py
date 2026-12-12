"""One model pool for the batch worker and recognize calls in one process (the local profile):
calls hold their model, the running job keeps its models, and a call waits for one batch.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest

from specivo_speech.core import settings_base, settings_database, settings_local
from specivo_speech.core.settings import (
    DaemonSettings,
    HousekeeperSettings,
    RealtimeSettings,
    Settings,
    load_daemon_settings,
)
from specivo_speech.engines import recognition_audio
from specivo_speech.engines.pool import ModelDoesNotFit
from specivo_speech.engines.turns import FairLock
from specivo_speech.engines.whisper import WhisperRecognizer
from specivo_speech.realtime.gate import Busy
from specivo_speech.realtime.pinned import build_shared
from specivo_speech.realtime.recognizers import SharedRecognizer
from specivo_speech.registry import catalogue
from specivo_speech.stages.types import AudioRef, Chunk, RecognizeOptions
from tests.test_model_pool import Rig, rig  # noqa: F401 (a fixture)


@contextmanager
def _thread(target: Any, *, start: bool = True) -> Generator[threading.Thread]:
    thread = threading.Thread(target=target, daemon=True)
    if start:
        thread.start()
    yield thread
    thread.join(10)
    assert not thread.is_alive()


# -- the pool ---------------------------------------------------------------------------------


def test_a_call_loads_its_model_once_and_it_stays(rig: Rig) -> None:  # noqa: F811
    p = rig.pool()
    for _ in range(2):
        with p.using("recognizer", "rec-a") as adapter:
            assert adapter.loaded == ("rec-a", "cpu")
    assert dict(p.stats.loads) == {"rec-a": 1}


def test_a_held_model_is_not_unloaded_for_idleness(rig: Rig) -> None:  # noqa: F811
    p = rig.pool()
    with p.using("recognizer", "rec-a"):
        rig.tick(1000)
        assert p.unload_idle(60) == []
    assert p.unload_idle(60) == []  # used a moment ago
    rig.tick(1000)
    assert p.unload_idle(60) == ["rec-a"]


def test_a_job_waits_for_the_room_a_call_holds(rig: Rig) -> None:  # noqa: F811
    p = rig.pool(host_mb=3500)
    p.expect(["rec-c"])
    with _thread(lambda: p.load("recognizer", "rec-c"), start=False) as job:
        with p.using("recognizer", "rec-a") as adapter:
            job.start()
            job.join(0.2)
            assert job.is_alive() and adapter.loaded is not None
            with p.using("recognizer", "rec-a") as again:  # another call still gets in
                assert again is adapter
        job.join(10)
    assert p.loaded_ids() == ["rec-c"]


def test_a_call_never_takes_the_models_of_the_running_job(rig: Rig) -> None:  # noqa: F811
    p = rig.pool(host_mb=3500)
    p.expect(["rec-c"])
    p.load("recognizer", "rec-c")
    with pytest.raises(ModelDoesNotFit), p.using("recognizer", "rec-a"):
        pass
    assert p.loaded_ids() == ["rec-c"]
    p.job_done()
    with p.using("recognizer", "rec-a"):  # no job: the model it left may go
        assert p.loaded_ids() == ["rec-a"]


def test_a_call_counts_its_decode_memory_besides_the_jobs(rig: Rig) -> None:  # noqa: F811
    p = rig.pool(host_mb=4200, whisper_batch_size=16)
    p.expect(["dec-a"])
    p.load("recognizer", "dec-a")  # 1000 and 1500 to decode
    with pytest.raises(ModelDoesNotFit), p.using("recognizer", "dec-b"):  # 1000 and 800: 4300 together
        pass
    p.job_done()
    p.load("recognizer", "dec-b")  # for a job one decode at a time is enough
    assert sorted(p.loaded_ids()) == ["dec-a", "dec-b"]


def test_a_loaded_model_answers_while_another_one_loads(rig: Rig) -> None:  # noqa: F811
    p = rig.pool()
    p.load("recognizer", "rec-a")
    loading, go_on = threading.Event(), threading.Event()
    slow = p.adapter("recognizer", "rec-b")

    def load(*_: Any) -> None:
        loading.set()
        assert go_on.wait(10)

    slow.load = load
    with _thread(lambda: p.load("recognizer", "rec-b")):
        assert loading.wait(10)
        with p.using("recognizer", "rec-a"):
            assert p.loaded_ids() == ["rec-a"]
            assert p.unload_idle(1) == []
        go_on.set()


# -- turns ------------------------------------------------------------------------------------


def test_the_lock_goes_to_who_asked_first() -> None:
    lock, order, waiting = FairLock(), [], []

    def take(i: int) -> None:
        with lock:
            order.append(i)

    with lock:
        for i in range(5):
            waiting.append(threading.Thread(target=take, args=(i,)))
            waiting[-1].start()
            while len(lock._waiting) <= i:
                time.sleep(0.001)
    for thread in waiting:
        thread.join(10)
    assert order == list(range(5))
    with lock:  # free again
        pass


def test_a_call_waits_for_one_batch_not_for_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(recognition_audio, "read_pcm", lambda *_: np.zeros(16000, dtype=np.float32))
    running, overlaps, texts = threading.Lock(), [], []
    batch_started = threading.Event()

    class Backend:
        def transcribe(self, pcms: Any, language: str) -> list[str]:
            overlaps.append(not running.acquire(blocking=False))
            batch_started.set()
            time.sleep(0.02)
            running.release()
            return ["words"] * len(pcms)

    recognizer = WhisperRecognizer(batch_size=1)
    recognizer._model = Backend()  # ty: ignore[invalid-assignment]
    chunks = [Chunk(index=i, start_ms=i * 1000, end_ms=(i + 1) * 1000, language="en") for i in range(20)]

    class Context:
        def check(self) -> None:
            pass

    def batch() -> None:
        audio = AudioRef(path=Path("unused.wav"), duration_ms=20_000)
        texts.extend(recognizer.recognize(audio, chunks, RecognizeOptions(), ctx=Context()))  # ty: ignore

    with _thread(batch):
        assert batch_started.wait(10)
        recognizer.transcribe_pcm(np.zeros(16000, dtype=np.float32), "en")
        assert len(texts) < 10  # the file is far from done
    assert len(texts) == 20 and not any(overlaps)


# -- recognize on the pool -------------------------------------------------------------------


class _Pool:
    """The installed models, and a pool without room for another one."""

    device = "cpu"

    def __init__(self, *ids: str) -> None:
        self.ids = ids

    def loadable_entries(self) -> list[Any]:
        return [catalogue.cached().require(model_id) for model_id in self.ids]

    def adapter(self, kind: str, model_id: str) -> Any:
        return None

    @contextmanager
    def using(self, kind: str, model_id: str) -> Generator[Any]:
        raise ModelDoesNotFit(model_id)
        yield


def test_every_installed_model_that_can_recognize_is_offered() -> None:
    models = build_shared(RealtimeSettings(), _Pool("silero-vad-v6", "whisper-small", "gigaam-v4-ctc"))  # ty: ignore
    assert models is not None and models.ready
    assert sorted(models.ids) == ["gigaam-v4-ctc", "whisper-small"]
    assert build_shared(RealtimeSettings(), _Pool("silero-vad-v6")) is None  # ty: ignore


def test_named_models_are_the_only_ones_and_warm_up_first() -> None:
    settings = RealtimeSettings(REALTIME_MODELS="whisper-small")
    models = build_shared(settings, _Pool("whisper-small", "gigaam-v4-ctc"))  # ty: ignore
    assert models is not None and models.ids == ["whisper-small"] and not models.ready


def test_no_room_beside_the_job_is_busy() -> None:
    recognizer = SharedRecognizer(_Pool(), catalogue.cached().require("whisper-small"))  # ty: ignore
    with pytest.raises(Busy):
        recognizer.recognize(np.zeros(10), word_timestamps=False)


# -- the settings ------------------------------------------------------------------------------


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    """An environment of the test's own, whose working directory has a ``.env`` (the suite
    turns that off)."""
    for settings in (DaemonSettings, Settings, HousekeeperSettings, RealtimeSettings):
        monkeypatch.setitem(cast(Any, settings.model_config), "env_file", ".env")
    made = {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}
    monkeypatch.setattr(os, "environ", made)
    monkeypatch.setattr(settings_database, "_sqlite_accepted", False)
    monkeypatch.setattr(settings_base, "_env_file", None)
    monkeypatch.chdir(tmp_path)
    return made


def test_the_profile_decides_what_it_is(environment: dict[str, str], tmp_path: Path) -> None:
    (tmp_path / "a dir").mkdir()
    (tmp_path / "a dir" / ".env").write_text("BLOB_STORE=s3\nS3_BUCKET=speech\nDATABASE_URL=postgresql://db/s\n")
    (tmp_path / ".env").write_text("DEVICE=cuda\nWORKER_MEMORY_BUDGET_MB=1\n")  # of something else
    environment.update(WEBHOOK_DELIVERY_ENABLED="true", URL_FETCH_ENABLED="true", METRICS_PORT="9400")
    settings_local.apply(tmp_path / "a dir", "k" * 40)
    daemon, api, housekeeper = load_daemon_settings(), Settings(), HousekeeperSettings()
    assert daemon.database_url.database == str(tmp_path / "a dir" / "speech.db")
    assert (daemon.blob_store, daemon.blob_local_dir) == ("local", str(tmp_path / "a dir" / "blobs"))
    assert (daemon.device, daemon.compute_type, daemon.models_dir) == ("cpu", "int8", tmp_path / "a dir" / "models")
    assert daemon.worker_memory_budget_mb != 1 and daemon.whisper_batch_size == 1
    assert not (api.webhooks_enabled or api.url_fetch_enabled or housekeeper.webhook_delivery_enabled)
    assert (api.metrics_port, api.secret_keys()[0]) == (0, "k" * 40)


def test_the_environment_and_the_env_file_change_the_rest(environment: dict[str, str], tmp_path: Path) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / ".env").write_text(
        f"DEVICE=cuda\nMODELS_DIR={tmp_path / 'elsewhere'}\nWARM_MODELS=whisper-base\n"
    )
    environment.update(COMPUTE_TYPE="float16", WHISPER_BATCH_SIZE="4", REALTIME_MODELS="whisper-small,whisper-base")
    settings_local.apply(tmp_path / "data", "k" * 40)
    daemon = load_daemon_settings()
    assert (daemon.device, daemon.compute_type, daemon.models_dir) == ("cuda", "float16", tmp_path / "elsewhere")
    assert daemon.whisper_batch_size == 4
    assert daemon.warm_model_ids() == ("whisper-base", "whisper-small")

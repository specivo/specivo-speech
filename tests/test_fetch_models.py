"""specivo-speech fetch-models: weights downloaded explicitly into the models directory."""

from __future__ import annotations

import hashlib
import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest

from specivo_speech.core import models_dir
from specivo_speech.registry import fetch as fm


@pytest.fixture
def models(environ, tmp_path):
    """MODELS_DIR of the test; the cache variables come back afterwards."""
    root = tmp_path / "models"
    environ.setenv("MODELS_DIR", str(root))
    return root


@pytest.fixture
def fake_gigaam(monkeypatch, models):
    """A stand-in for the gigaam package: download writes known bytes."""
    payload = {"v4_ctc": b"weights-v4", "vad": b"weights-vad"}
    calls: list[str] = []
    mod = types.ModuleType("gigaam")
    mod._CACHE_DIR = str(models_dir.gigaam_dir(models))
    mod._MODEL_HASHES = {k: hashlib.md5(v).hexdigest() for k, v in payload.items()}

    def _download_model(name, root):
        calls.append(name)
        path = Path(root) / f"{name}.ckpt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload[name])
        return name, str(path)

    mod._download_model = _download_model
    monkeypatch.setitem(sys.modules, "gigaam", mod)
    mod.calls = calls
    mod.payload = payload
    return mod


def test_downloads_checkpoint_and_vad(fake_gigaam):
    assert fm.main(["gigaam-v4-ctc"]) == 0
    cache = Path(fake_gigaam._CACHE_DIR)
    assert (cache / "v4_ctc.ckpt").read_bytes() == b"weights-v4"
    assert (cache / "vad.ckpt").exists()
    assert fake_gigaam.calls == ["v4_ctc", "vad"]


def test_second_run_downloads_nothing(fake_gigaam, capsys):
    fm.main(["gigaam-v4-ctc"])
    fake_gigaam.calls.clear()
    assert fm.main(["gigaam-v4-ctc"]) == 0
    assert fake_gigaam.calls == []
    assert "present" in capsys.readouterr().out


def test_corrupt_file_is_fetched_again(fake_gigaam):
    cache = Path(fake_gigaam._CACHE_DIR)
    cache.mkdir(parents=True)
    (cache / "v4_ctc.ckpt").write_bytes(b"half a download")
    assert fm.main(["gigaam-v4-ctc"]) == 0
    assert (cache / "v4_ctc.ckpt").read_bytes() == b"weights-v4"


def test_wrong_checksum_after_download_fails(fake_gigaam):
    fake_gigaam.payload["v4_ctc"] = b"tampered"
    assert fm.main(["gigaam-v4-ctc"]) == 1
    assert not (Path(fake_gigaam._CACHE_DIR) / "v4_ctc.ckpt").exists()


def test_network_failure_exits_non_zero(fake_gigaam, capsys):
    def offline(name, root):
        raise OSError("no route to host")

    fake_gigaam._download_model = offline
    assert fm.main(["gigaam-v4-ctc"]) == 1
    assert "FAILED" in capsys.readouterr().err


class _FakeUtils(types.ModuleType):
    download_model: Callable[..., str]


@pytest.fixture
def fake_whisper(monkeypatch, models):
    """A stand-in for faster_whisper.utils.download_model over a cache in memory."""
    import os

    cached: set[str] = set()
    calls: list[tuple[str, bool, str]] = []
    utils = _FakeUtils("faster_whisper.utils")

    def download_model(name, local_files_only=False):
        calls.append((name, local_files_only, os.environ["HF_HUB_CACHE"]))
        if local_files_only and name not in cached:
            raise FileNotFoundError(name)
        cached.add(name)
        return name

    utils.download_model = download_model
    monkeypatch.setitem(sys.modules, "faster_whisper", types.ModuleType("faster_whisper"))
    monkeypatch.setitem(sys.modules, "faster_whisper.utils", utils)
    # NLTK's sentence splitter for the aligner (tests/test_models_dir.py covers it).
    monkeypatch.setattr(models_dir, "ensure_punkt", lambda: calls.append(("punkt_tab", False, "")) or "present")
    return calls


def test_whisper_lands_in_the_hub_cache_under_models_dir(fake_gigaam, fake_whisper, models, capsys):
    assert fm.main(["whisper-base"]) == 0
    assert fake_whisper == [
        ("base", True, str(models / "huggingface" / "hub")),
        ("base", False, str(models / "huggingface" / "hub")),
        ("punkt_tab", False, ""),
    ]
    assert "whisper-base: weights downloaded" in capsys.readouterr().out
    fake_whisper.clear()
    assert fm.main(["whisper-base"]) == 0
    assert [c[1] for c in fake_whisper] == [True, False]
    assert "whisper-base: weights present" in capsys.readouterr().out
    assert fake_gigaam.calls == []


def test_whisper_download_failure_exits_non_zero(fake_whisper, monkeypatch, models, capsys):
    import faster_whisper.utils as utils

    def offline(name, local_files_only=False):
        raise OSError("no route to host")

    monkeypatch.setattr(utils, "download_model", offline)
    assert fm.main(["whisper-base"]) == 1
    assert "FAILED" in capsys.readouterr().err


def test_unknown_model_fails(fake_gigaam):
    assert fm.main(["no-such-model"]) == 1


def test_defaults_come_from_the_environment_without_repeats(monkeypatch):
    monkeypatch.setenv("REALTIME_MODEL", "gigaam-v4-ctc")
    monkeypatch.setenv("DEFAULT_MODEL", "gigaam-v4-ctc")
    assert fm.default_model_ids() == ["gigaam-v4-ctc"]
    monkeypatch.delenv("DEFAULT_MODEL")
    assert fm.default_model_ids() == ["gigaam-v4-ctc", "whisper-large-v3"]


def test_files_land_under_models_dir(fake_gigaam, models):
    assert fm.main(["gigaam-v4-ctc"]) == 0
    assert (models / "gigaam" / "vad.ckpt").exists()
    assert (models / "gigaam" / "v4_ctc.ckpt").exists()


def test_fetch_ignores_read_only_mode_but_needs_write_access(fake_gigaam, environ, models):
    environ.setenv("MODELS_READ_ONLY", "true")
    assert fm.main(["gigaam-v4-ctc"]) == 0
    assert (models / "gigaam" / "v4_ctc.ckpt").exists()


def test_cache_dir_option_is_gone(fake_gigaam):
    with pytest.raises(SystemExit):
        fm.main(["--cache-dir", "/tmp/x", "gigaam-v4-ctc"])


def test_defaults_skip_an_engine_this_image_lacks(monkeypatch, capsys):
    monkeypatch.setattr(fm.reg, "engine_installed", lambda spec: spec.engine != "gigaam")
    assert fm.installed_defaults(["gigaam-v4-ctc", "whisper-base"]) == ["whisper-base"]
    assert "gigaam-v4-ctc: skipped" in capsys.readouterr().out
    assert fm.installed_defaults(["no-such-model"]) == ["no-such-model"]  # fails later, as before

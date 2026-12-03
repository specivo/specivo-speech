"""specivo-speech fetch-models: weights downloaded explicitly into the engine cache."""

from __future__ import annotations

import hashlib
import sys
import types
from pathlib import Path

import pytest

from specivo_speech.registry import fetch as fm


@pytest.fixture
def fake_gigaam(monkeypatch, tmp_path):
    """A stand-in for the gigaam package: download writes known bytes."""
    payload = {"v4_ctc": b"weights-v4", "vad": b"weights-vad"}
    calls: list[str] = []
    mod = types.ModuleType("gigaam")
    mod._CACHE_DIR = str(tmp_path / "cache")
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


def test_other_engines_are_left_to_themselves(fake_gigaam, capsys):
    assert fm.main(["whisper-large-v3"]) == 0
    assert fake_gigaam.calls == []
    assert "fetches its weights itself" in capsys.readouterr().out


def test_unknown_model_fails(fake_gigaam):
    assert fm.main(["no-such-model"]) == 1


def test_defaults_come_from_the_environment_without_repeats(monkeypatch):
    monkeypatch.setenv("REALTIME_MODEL", "gigaam-v4-ctc")
    monkeypatch.setenv("DEFAULT_MODEL", "gigaam-v4-ctc")
    assert fm.default_model_ids() == ["gigaam-v4-ctc"]
    monkeypatch.delenv("DEFAULT_MODEL")
    assert fm.default_model_ids() == ["gigaam-v4-ctc", "whisper-large-v3"]


def test_cache_dir_option(fake_gigaam, tmp_path):
    target = tmp_path / "elsewhere"
    assert fm.main(["--cache-dir", str(target), "gigaam-v4-ctc"]) == 0
    assert (target / "vad.ckpt").exists()

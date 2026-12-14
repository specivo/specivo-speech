"""core.models_dir: the setting, the cache variables, the start-up check, read-only mode."""

from __future__ import annotations

import json
import os
import stat
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.cli import main as cli
from specivo_speech.core import models_dir as md
from specivo_speech.core.settings import EngineSettings, default_models_dir
from specivo_speech.registry import catalogue
from specivo_speech.registry.catalogue import ModelEntry

needs_permissions = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores directory permissions"
)


def _spec(model_id: str) -> ModelEntry:
    return catalogue.cached().require(model_id)


def _settings(tmp_path: Path, read_only: bool = False, name: str = "models") -> EngineSettings:
    return EngineSettings(MODELS_DIR=str(tmp_path / name), MODELS_READ_ONLY=read_only)


@pytest.fixture(autouse=True)
def _umask():
    """prepare() for writing tightens the process umask: give it back after each test."""
    previous = os.umask(0o022)
    os.umask(previous)
    yield
    os.umask(previous)


@pytest.fixture
def locked(tmp_path):
    """Directories made read-only (or unreadable) by a test, given back afterwards."""
    dirs: list[Path] = []

    def lock(path: Path, mode: int = stat.S_IRUSR | stat.S_IXUSR) -> Path:
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(mode)
        dirs.append(path)
        return path

    yield lock
    for d in dirs:
        d.chmod(stat.S_IRWXU)


# -- the setting -------------------------------------------------------------


def test_native_default_is_under_the_users_data_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_models_dir() == tmp_path / ".local" / "share" / "specivo-speech" / "models"
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert default_models_dir() == tmp_path / "data" / "specivo-speech" / "models"
    monkeypatch.setenv("XDG_DATA_HOME", "relative/ignored")  # the XDG rule: only absolute paths count
    assert default_models_dir() == tmp_path / ".local" / "share" / "specivo-speech" / "models"


def test_setting_reads_models_dir_and_read_only(environ, tmp_path):
    environ.setenv("MODELS_DIR", str(tmp_path / "m"))
    environ.setenv("MODELS_READ_ONLY", "true")
    settings = EngineSettings()
    assert settings.models_dir == tmp_path / "m"
    assert settings.models_read_only is True


def test_empty_models_dir_means_the_default(environ, monkeypatch, tmp_path):
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    environ.setenv("MODELS_DIR", "")
    assert EngineSettings().models_dir == default_models_dir()
    assert EngineSettings().models_read_only is True, "workers only read the directory by default"


def test_models_dir_expands_the_home_directory(environ, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    environ.setenv("MODELS_DIR", "~/weights")
    assert EngineSettings().models_dir == tmp_path / "weights"


# -- the cache variables -----------------------------------------------------


def test_every_cache_variable_points_under_the_directory(tmp_path):
    env = md.cache_environment(tmp_path, read_only=False)
    assert set(env) == {
        "HF_HOME",
        "HF_HUB_CACHE",
        "HF_ASSETS_CACHE",
        "HF_XET_CACHE",
        "TORCH_HOME",
        "XDG_CACHE_HOME",
        "NLTK_DATA",
    }
    assert all(Path(v).is_relative_to(tmp_path) for v in env.values())
    assert env["HF_HUB_CACHE"] == str(tmp_path / "huggingface" / "hub")
    assert env["TORCH_HOME"] == str(tmp_path / "torch")


def test_read_only_turns_the_hub_offline(tmp_path):
    assert md.cache_environment(tmp_path, read_only=True)["HF_HUB_OFFLINE"] == "1"
    assert "HF_HUB_OFFLINE" not in md.cache_environment(tmp_path, read_only=False)


def test_prepare_sets_the_variables_and_drops_legacy_ones(environ, tmp_path):
    environ.setenv("TRANSFORMERS_CACHE", "/elsewhere")
    environ.setenv("HUGGINGFACE_HUB_CACHE", "/elsewhere")
    root = md.prepare(_settings(tmp_path))
    assert root == tmp_path / "models"
    assert root.is_dir()
    assert os.environ["HF_HOME"] == str(root / "huggingface")
    assert os.environ["TORCH_HOME"] == str(root / "torch")
    assert "TRANSFORMERS_CACHE" not in os.environ
    assert "HUGGINGFACE_HUB_CACHE" not in os.environ
    assert os.environ["PYANNOTE_METRICS_ENABLED"] == "false"
    assert os.environ["HF_HUB_DISABLE_TELEMETRY"] == "1"
    assert (root / "nltk_data").is_dir()  # NLTK downloads only into a directory that exists


def test_a_writable_directory_clears_an_inherited_offline_flag(environ, tmp_path):
    environ.setenv("HF_HUB_OFFLINE", "1")
    md.prepare(_settings(tmp_path))
    assert "HF_HUB_OFFLINE" not in os.environ


def test_prepare_keeps_an_operators_metrics_choice(environ, tmp_path):
    environ.setenv("PYANNOTE_METRICS_ENABLED", "true")
    md.prepare(_settings(tmp_path))
    assert os.environ["PYANNOTE_METRICS_ENABLED"] == "true"


def test_prepare_warns_when_a_library_was_imported_first(environ, monkeypatch, tmp_path, caplog):
    monkeypatch.setitem(sys.modules, "huggingface_hub", types.ModuleType("huggingface_hub"))
    md.prepare(_settings(tmp_path))
    assert "huggingface_hub" in caplog.text


# -- the start-up check ------------------------------------------------------


@needs_permissions
def test_unwritable_directory_stops_with_the_fix(environ, tmp_path, locked):
    locked(tmp_path / "models")
    with pytest.raises(md.ModelsDirError) as caught:
        md.prepare(_settings(tmp_path))
    message = str(caught.value)
    assert "not writable" in message
    assert "chown -R 10005:10005" in message
    assert "user:" in message
    assert "models install" in message and "MODELS_READ_ONLY=true" in message
    assert "HF_HOME" not in os.environ  # nothing set before the check passed


@needs_permissions
def test_unwritable_cache_subdirectory_stops_too(environ, tmp_path, locked):
    locked(tmp_path / "models" / "huggingface")
    with pytest.raises(md.ModelsDirError, match="huggingface.*chown -R 10005:10005"):
        md.prepare(_settings(tmp_path))


@needs_permissions
def test_read_only_mode_accepts_a_read_only_directory(environ, tmp_path, locked):
    (tmp_path / "models" / "whisper-small").mkdir(parents=True)
    locked(tmp_path / "models")
    root = md.prepare(_settings(tmp_path, read_only=True))
    assert root == tmp_path / "models"
    assert os.environ["HF_HUB_OFFLINE"] == "1"


@needs_permissions
def test_read_only_mode_refuses_an_unreadable_directory(environ, tmp_path, locked):
    locked(tmp_path / "models", 0)
    with pytest.raises(md.ModelsDirError, match="cannot be read.*chown -R 10005:10005"):
        md.prepare(_settings(tmp_path, read_only=True))


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="owners and modes are POSIX")
@pytest.mark.parametrize("read_only", [True, False])
def test_a_models_directory_that_others_can_change_is_refused(environ, tmp_path, read_only):
    weights = tmp_path / "models" / "whisper-small" / "model.bin"
    weights.parent.mkdir(parents=True)
    weights.write_bytes(b"x")
    weights.chmod(0o664)
    with pytest.raises(md.ModelsDirError, match=r"MODELS_DIR .*model\.bin can be written by its group.*chmod -R go-w"):
        md.prepare(_settings(tmp_path, read_only=read_only))
    assert "HF_HOME" not in os.environ  # nothing set before the check passed
    weights.chmod(0o644)
    assert md.prepare(_settings(tmp_path, read_only=read_only)) == tmp_path / "models"


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="owners and modes are POSIX")
def test_install_writes_nothing_that_others_can_change(environ, tmp_path):
    """A umask of 002 would make the next start refuse what `models install` wrote."""
    previous = os.umask(0o002)
    try:
        root = md.prepare(_settings(tmp_path), writable=True)
        made = root / "new.bin"
        made.write_bytes(b"x")
        (root / "newdir").mkdir()
        assert stat.S_IMODE(made.stat().st_mode) & 0o022 == 0
        assert stat.S_IMODE((root / "newdir").stat().st_mode) & 0o022 == 0
        md.prepare(_settings(tmp_path, read_only=True))
    finally:
        os.umask(previous)


def test_read_only_mode_refuses_a_missing_directory(environ, tmp_path):
    with pytest.raises(md.ModelsDirError, match="does not exist.*models install"):
        md.prepare(_settings(tmp_path, read_only=True))


@needs_permissions
def test_install_needs_write_access_even_in_read_only_mode(environ, tmp_path, locked):
    locked(tmp_path / "models")
    with pytest.raises(md.ModelsDirError, match="not writable"):
        md.prepare(_settings(tmp_path, read_only=True), writable=True)


@needs_permissions
def test_realtime_command_exits_with_the_fix(environ, tmp_path, locked, capsys):
    locked(tmp_path / "models", 0)  # the worker only reads it: unreadable stops it
    environ.setenv("MODELS_DIR", str(tmp_path / "models"))
    import specivo_speech.realtime.__main__ as realtime_main

    environ.setattr(realtime_main, "_harden", lambda settings: None)  # not this process
    started: list[object] = []
    environ.setattr(realtime_main.uvicorn, "run", lambda *a, **k: started.append(a))
    assert cli.main(["realtime"]) == 2
    assert started == []
    assert "chown -R 10005:10005" in capsys.readouterr().err


# -- a model that is not installed -------------------------------------------


def test_loading_turns_a_missing_file_into_not_installed(tmp_path):
    settings = _settings(tmp_path, read_only=True)
    loading = md.loading("Whisper model whisper-base", "whisper-base", settings)
    with pytest.raises(md.ModelNotInstalled) as caught, loading:
        raise FileNotFoundError("not in the cache")
    message = str(caught.value)
    assert "workers never download" in message
    assert "specivo-speech models install whisper-base" in message
    assert isinstance(caught.value.__cause__, FileNotFoundError)


def test_loading_turns_a_missing_file_into_not_installed_when_writable_too(tmp_path):
    with pytest.raises(md.ModelNotInstalled, match="models verify"), md.loading("x", "x", _settings(tmp_path)):
        raise FileNotFoundError("not there")


def test_a_model_without_a_manifest_is_not_installed(tmp_path):
    from specivo_speech.engines.gigaam_asr import checkpoint_dir

    spec = _spec("gigaam-v4-ctc")
    settings = _settings(tmp_path, read_only=True)
    with pytest.raises(md.ModelNotInstalled, match="models install gigaam-v4-ctc"):
        checkpoint_dir(spec, settings)


class _FakeWhisperx(types.ModuleType):
    load_align_model: Callable[..., Any]


@pytest.fixture
def fake_whisperx(monkeypatch):
    """A stand-in for whisperx's aligner loader: fails like a model missing from the cache."""
    calls: list[dict] = []
    pkg = _FakeWhisperx("whisperx")

    def load_align_model(**kwargs):
        calls.append(kwargs)
        raise ValueError("could not be found")

    pkg.load_align_model = load_align_model
    monkeypatch.setitem(sys.modules, "whisperx", pkg)
    monkeypatch.setitem(sys.modules, "whisperx.alignment", types.ModuleType("whisperx.alignment"))
    monkeypatch.setattr(md, "ensure_punkt", lambda settings: "present")  # covered below
    return calls


def _installed_here(entry: ModelEntry, root: Path) -> None:
    """A manifest that says ``entry`` is installed (the files are not needed to load a fake)."""
    from specivo_speech.registry import installed

    target = root / entry.id
    target.mkdir(parents=True)
    manifest = {"manifest_version": 1, "id": entry.id, "source_files": installed.pins(entry), "files": []}
    (target / installed.MANIFEST).write_text(json.dumps(manifest))


def test_an_aligner_that_is_not_installed_names_the_install_command(environ, fake_whisperx, tmp_path):
    from specivo_speech.engines import align

    environ.setenv("MODELS_DIR", str(tmp_path))
    with pytest.raises(md.ModelNotInstalled, match="models install wav2vec2-large-xlsr-53-th"):
        align._load_backend(_spec("wav2vec2-large-xlsr-53-th"), "th", "cpu")
    assert fake_whisperx == []


def test_an_installed_aligner_loads_from_its_directory_only(environ, fake_whisperx, tmp_path):
    from specivo_speech.engines import align
    from specivo_speech.stages.errors import PermanentStageError

    environ.setenv("MODELS_DIR", str(tmp_path))
    hub_model, torch_bundle = _spec("wav2vec2-large-xlsr-53-th"), _spec("wav2vec2-base-960h-en")
    _installed_here(hub_model, tmp_path)
    _installed_here(torch_bundle, tmp_path)
    with pytest.raises(PermanentStageError) as caught:
        align._load_backend(hub_model, "th", "cpu")
    assert caught.value.code == "alignment_unavailable"
    with pytest.raises(PermanentStageError):
        align._load_backend(torch_bundle, "en", "cpu")
    first, second = fake_whisperx
    assert (first["model_name"], first["model_dir"]) == (str(tmp_path / hub_model.id), None)
    assert (second["model_name"], second["model_dir"]) == ("WAV2VEC2_ASR_BASE_960H", str(tmp_path / torch_bundle.id))
    assert first["model_cache_only"] is True and second["model_cache_only"] is True


# -- NLTK's sentence splitter ------------------------------------------------


@pytest.fixture
def nltk_downloads(monkeypatch):
    import nltk

    calls: list[tuple[str, str]] = []

    def download(package: str, download_dir: str, quiet: bool = False) -> bool:
        calls.append((package, download_dir))
        (Path(download_dir) / "tokenizers" / package).mkdir(parents=True)
        return True

    monkeypatch.setattr(nltk, "download", download)
    return calls


def test_punkt_is_downloaded_under_models_dir_once(nltk_downloads, tmp_path):
    settings = _settings(tmp_path)
    assert md.ensure_punkt(settings, download=True) == "downloaded"
    assert nltk_downloads == [("punkt_tab", str(tmp_path / "models" / "nltk_data"))]
    assert md.ensure_punkt(settings) == "present"
    assert len(nltk_downloads) == 1


def test_a_worker_never_downloads_punkt(nltk_downloads, tmp_path):
    with pytest.raises(md.ModelNotInstalled, match="punkt_tab.*models install"):
        md.ensure_punkt(_settings(tmp_path))
    assert nltk_downloads == []


@pytest.mark.skipif(os.name != "posix", reason="NLTK checks ownership and modes on POSIX only")
def test_a_punkt_nltk_refuses_names_the_permission_fix(nltk_downloads, tmp_path):
    settings = _settings(tmp_path)
    md.ensure_punkt(settings, download=True)
    root = tmp_path / "models" / "nltk_data"
    root.chmod(0o775)  # group-writable: NLTK will not read from it
    with pytest.raises(md.ModelsDirError, match="chmod -R go-w"):
        md.ensure_punkt(settings)
    with pytest.raises(md.ModelsDirError, match="chmod -R go-w"):
        md.ensure_punkt(settings, download=True)
    assert len(nltk_downloads) == 1


def test_a_failed_punkt_download_is_an_os_error(monkeypatch, tmp_path):
    import nltk

    monkeypatch.setattr(nltk, "download", lambda *a, **k: False)
    with pytest.raises(OSError, match="punkt_tab"):
        md.ensure_punkt(_settings(tmp_path), download=True)

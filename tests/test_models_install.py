"""``models install`` and ``models verify``: pinned files downloaded (network faked),
checked by sha256, converted when the catalogue says so, put in place in one move, and
found again by the workers (``installed.require``)."""

from __future__ import annotations

import hashlib
import io
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from specivo_speech.core.models_dir import ModelNotInstalled
from specivo_speech.registry import catalogue, installed
from specivo_speech.registry.catalogue import ModelEntry
from specivo_speech.registry.install import InstallError, InstallOptions, install, verify

REVISION = "0123456789abcdef0123456789abcdef01234567"
FILES = {"config.json": b'{"tiny": true}', "model.bin": b"tiny weights"}


def _pin(path: str, data: bytes, **extra: Any) -> dict[str, Any]:
    return {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), **extra}


def _entry(files: dict[str, bytes] = FILES, **kw: Any) -> ModelEntry:
    artifact: dict[str, Any] = {
        "source": "huggingface",
        "repo": "example/tiny",
        "revision": REVISION,
        "files": [_pin(p, d) for p, d in files.items()],
    }
    artifact.update(kw.pop("artifact", {}))
    kw.setdefault("licence", {"weights": "MIT"})
    values = {
        "id": "tiny-en",
        "label": "Tiny",
        "kind": "recognizer",
        "adapter": "faster-whisper",
        "languages": ["en"],
        "devices": [{"device": "cpu", "compute_types": ["int8"], "memory_mb": 100}],
        "artifacts": [artifact],
        **kw,
    }
    return ModelEntry.model_validate(values)


class Hub:
    """Serves bytes by URL; records what was asked and with which secret headers."""

    def __init__(self, served: dict[str, bytes]) -> None:
        self.served = served
        self.asked: list[tuple[str, dict[str, str]]] = []

    @contextmanager
    def __call__(self, url: str, secret_headers: dict[str, str]):
        self.asked.append((url, dict(secret_headers)))
        if url not in self.served:
            raise OSError(f"404 {url}")
        yield io.BytesIO(self.served[url])


def _hub(files: dict[str, bytes] = FILES, repo: str = "example/tiny") -> Hub:
    return Hub({f"https://hub.test/{repo}/resolve/{REVISION}/{p}": d for p, d in files.items()})


def _options(hub: Hub, **kw: Any) -> InstallOptions:
    return InstallOptions(hub_url="https://hub.test", opener=hub, report=lambda _line: None, **kw)


def test_install_downloads_checks_and_writes_the_manifest(tmp_path: Path) -> None:
    entry, hub = _entry(), _hub()
    assert install(entry, tmp_path, _options(hub)) == "installed"
    target = tmp_path / "tiny-en"
    assert (target / "model.bin").read_bytes() == b"tiny weights"
    manifest = json.loads((target / "installed.json").read_text())
    assert manifest["revisions"] == [REVISION] and manifest["source_files"] == installed.pins(entry)
    assert installed.require(entry, tmp_path) == target
    assert verify(entry, tmp_path) == []
    assert not (tmp_path / ".staging" / "tiny-en").exists()
    hub.asked.clear()
    assert install(entry, tmp_path, _options(hub)) == "present" and hub.asked == []


def test_a_model_stays_installed_when_its_repository_is_renamed(tmp_path: Path) -> None:
    """Only the pinned files decide: the same revision and hashes under another name."""
    entry = _entry()
    install(entry, tmp_path, _options(_hub()))
    renamed = entry.model_copy(
        update={"artifacts": [a.model_copy(update={"repo": "example/renamed"}) for a in entry.artifacts]}
    )
    assert installed.require(renamed, tmp_path) == tmp_path / "tiny-en"
    assert verify(renamed, tmp_path) == []
    nothing = Hub({})
    assert install(renamed, tmp_path, _options(nothing)) == "present" and nothing.asked == []


def test_a_download_that_does_not_match_leaves_nothing(tmp_path: Path) -> None:
    hub = _hub({**FILES, "model.bin": b"tiny weightZ"})
    with pytest.raises(InstallError, match="the catalogue pins"):
        install(_entry(), tmp_path, _options(hub))
    assert not (tmp_path / "tiny-en").exists()
    assert not list((tmp_path / ".staging").rglob("*.part"))
    with pytest.raises(ModelNotInstalled, match="models install tiny-en"):
        installed.require(_entry(), tmp_path)


def test_an_interrupted_install_keeps_the_verified_files(tmp_path: Path) -> None:
    hub = _hub({"config.json": FILES["config.json"]})  # model.bin fails
    with pytest.raises(InstallError, match="download failed"):
        install(_entry(), tmp_path, _options(hub))
    hub = _hub()
    install(_entry(), tmp_path, _options(hub))
    assert [url.rsplit("/", 1)[1] for url, _ in hub.asked] == ["model.bin"]


def test_verify_finds_a_changed_file_and_force_repairs_it(tmp_path: Path) -> None:
    entry = _entry()
    install(entry, tmp_path, _options(_hub()))
    (tmp_path / "tiny-en" / "model.bin").write_bytes(b"tiny weightZ")  # same size
    assert verify(entry, tmp_path) == ["model.bin does not match the sha256 in the manifest"]
    assert install(entry, tmp_path, _options(_hub(), force=True)) == "installed"
    assert verify(entry, tmp_path) == []


def test_a_changed_catalogue_entry_makes_the_install_stale(tmp_path: Path) -> None:
    install(_entry(), tmp_path, _options(_hub()))
    newer = _entry({**FILES, "model.bin": b"newer weights"})
    assert installed.status(newer, tmp_path).state is installed.State.STALE
    assert "install it again" in verify(newer, tmp_path)[0]
    assert verify(_entry(id="other-id"), tmp_path)[0].startswith("not installed")


def test_a_gated_model_needs_the_terms_and_a_token_sent_only_to_the_hub(tmp_path: Path) -> None:
    entry = _entry(gated=True, licence={"weights": "CC-BY-4.0", "terms_url": "https://hub.test/example/tiny"})
    with pytest.raises(InstallError, match="--accept-terms tiny-en"):
        install(entry, tmp_path, _options(_hub()))
    with pytest.raises(InstallError, match="set HF_TOKEN"):
        install(entry, tmp_path, _options(_hub(), accept_terms=frozenset({"tiny-en"})))
    hub = _hub()
    install(entry, tmp_path, _options(hub, accept_terms=frozenset({"tiny-en"}), token="hf_test_token"))
    assert {tuple(h.items()) for _, h in hub.asked} == {(("Authorization", "Bearer hf_test_token"),)}
    assert "hf_test_token" not in repr(_options(hub, token="hf_test_token"))
    assert "hf_test_token" not in (tmp_path / "tiny-en" / "installed.json").read_text()


def test_a_url_artifact_is_fetched_from_its_urls_without_the_token(tmp_path: Path) -> None:
    data = b"checkpoint"
    entry = _entry(
        artifact={
            "source": "url",
            "repo": None,
            "revision": None,
            "files": [_pin("v.ckpt", data, url="https://cdn.test/v.ckpt")],
        }
    )
    hub = Hub({"https://cdn.test/v.ckpt": data})
    install(entry, tmp_path, _options(hub, token="hf_test_token"))
    assert hub.asked == [("https://cdn.test/v.ckpt", {})]


def test_a_conversion_runs_with_the_quantization_of_the_device(tmp_path: Path) -> None:
    calls: list[tuple[str, tuple[str, ...]]] = []

    def converter(source: Path, target: Path, quantization: str, copy_files: tuple[str, ...]) -> None:
        assert (source / "model.bin").is_file()
        target.mkdir(parents=True)
        (target / "model.bin").write_bytes(b"converted " + quantization.encode())
        calls.append((quantization, copy_files))

    convert = {"to": "ctranslate2", "quantization": {"cpu": "int8", "cuda": "float16"}, "copy_files": ["config.json"]}
    entry = _entry(artifact={"convert": convert})
    install(entry, tmp_path, _options(_hub(), device="cuda", converter=converter))
    assert calls == [("float16", ("config.json",))]
    assert (tmp_path / "tiny-en" / "model.bin").read_bytes() == b"converted float16"
    manifest = json.loads((tmp_path / "tiny-en" / "installed.json").read_text())
    assert manifest["conversion"] == {"to": "ctranslate2", "quantization": "float16", "device": "cuda"}
    assert verify(entry, tmp_path) == []
    with pytest.raises(InstallError, match="no quantization for device mps"):
        install(entry, tmp_path / "other", _options(_hub(), device="mps", converter=converter))


def test_a_failed_conversion_installs_nothing(tmp_path: Path) -> None:
    def broken(*_: Any) -> None:
        raise MemoryError("out of memory")

    entry = _entry(artifact={"convert": {"to": "ctranslate2", "quantization": {"cpu": "int8"}}})
    with pytest.raises(InstallError, match="conversion to CTranslate2 failed"):
        install(entry, tmp_path, _options(_hub(), converter=broken))
    assert not (tmp_path / "tiny-en").exists()


def test_an_aligner_install_brings_the_sentence_splitter(tmp_path: Path) -> None:
    fetched: list[int] = []
    entry = _entry(kind="aligner", adapter="wav2vec2-align", capabilities={})
    install(entry, tmp_path, _options(_hub(), aligner_support=lambda: fetched.append(1) or "present"))
    assert fetched == [1]


def test_the_voice_activity_model_ships_in_its_package() -> None:
    silero = catalogue.cached().require("silero-vad-v6")
    assert installed.bundled(silero)
    assert install(silero, Path("/nonexistent"), InstallOptions(report=lambda _l: None)) == "bundled"
    assert verify(silero, Path("/nonexistent")) == []


def test_a_tiny_whisper_checkpoint_is_converted_for_real(tmp_path: Path) -> None:
    """The real CTranslate2 conversion on a randomly initialised Whisper of a few KB."""
    pytest.importorskip("transformers")
    ctranslate2 = pytest.importorskip("ctranslate2")
    from tests.tiny_whisper import write_tiny_whisper

    source = write_tiny_whisper(tmp_path / "hf")
    files = {p.name: p.read_bytes() for p in sorted(source.iterdir()) if p.is_file()}
    convert = {"to": "ctranslate2", "quantization": {"cpu": "int8"}, "copy_files": ["tokenizer_config.json"]}
    entry = _entry(files, artifact={"convert": convert})
    assert install(entry, tmp_path / "models", _options(_hub(files))) == "installed"
    target = installed.require(entry, tmp_path / "models")
    assert {"model.bin", "config.json", "vocabulary.json", "tokenizer_config.json"} <= {
        p.name for p in target.iterdir()
    }
    assert ctranslate2.models.Whisper(str(target), device="cpu").n_mels == 80
    assert verify(entry, tmp_path / "models") == []


# -- the command ---------------------------------------------------------------------


def test_the_command_lists_installs_and_verifies(environ, tmp_path: Path, capsys, monkeypatch) -> None:
    from specivo_speech.cli import models as command
    from specivo_speech.registry import install as install_module

    environ.setenv("MODELS_DIR", str(tmp_path))
    assert command.main(["list", "--json", "--kind", "vad"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [(m["id"], m["state"]) for m in listed["models"]] == [("silero-vad-v6", "installed")]
    assert command.main(["install", "whisper-tiny-unknown"]) == command.EXIT_USAGE
    assert "unknown model ids" in capsys.readouterr().err
    assert command.main(["verify"]) == 0
    assert capsys.readouterr().out == "silero-vad-v6: verified\n", "only the one shipped in its package"

    entry = catalogue.cached().require("whisper-base")
    files = {f.path: b"x" for f in entry.artifacts[0].files}
    monkeypatch.setattr(install_module, "urlopen", _hub(files, repo="Systran/faster-whisper-base"))
    environ.setenv("HF_ENDPOINT", "https://hub.test")
    assert command.main(["install", "whisper-base", "--device", "cpu"]) == command.EXIT_FAILED
    assert "whisper-base: FAILED" in capsys.readouterr().err, "the fake bytes do not match the pins"
    assert not (tmp_path / "whisper-base").exists()


def test_the_conversion_runs_offline_without_the_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    monkeypatch.setenv("HF_TOKEN", "hf_secret")
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    seen: dict[str, str | None] = {}

    def converter(source: Path, target: Path, quantization: str, copy_files: tuple[str, ...]) -> None:
        seen.update(offline=os.environ.get("HF_HUB_OFFLINE"), token=os.environ.get("HF_TOKEN"))
        target.mkdir(parents=True)
        (target / "model.bin").write_bytes(b"converted")

    entry = _entry(artifact={"convert": {"to": "ctranslate2", "quantization": {"cpu": "int8"}}})
    install(entry, tmp_path, _options(_hub(), converter=converter))
    assert seen == {"offline": "1", "token": None}
    assert os.environ["HF_TOKEN"] == "hf_secret" and "HF_HUB_OFFLINE" not in os.environ, "restored after"


def test_only_the_pinned_files_are_installed(tmp_path: Path) -> None:
    stray = tmp_path / ".staging" / "tiny-en" / "files" / "old" / "weights.bin"
    stray.parent.mkdir(parents=True)
    stray.write_bytes(b"from an older entry")
    install(_entry(), tmp_path, _options(_hub()))
    assert sorted(p.name for p in (tmp_path / "tiny-en").rglob("*")) == ["config.json", "installed.json", "model.bin"]


def test_one_install_of_a_model_at_a_time(tmp_path: Path) -> None:
    from specivo_speech.registry.install import _exclusive

    with _exclusive(tmp_path, "tiny-en"), pytest.raises(InstallError, match="another install of it is running"):
        install(_entry(), tmp_path, _options(_hub()))
    assert install(_entry(), tmp_path, _options(_hub())) == "installed", "the lock is released"


def test_a_failed_move_puts_the_old_install_back(tmp_path: Path) -> None:
    from specivo_speech.registry.install import _move_into_place

    install(_entry(), tmp_path, _options(_hub()))
    staging = tmp_path / ".staging" / "tiny-en"
    with pytest.raises(FileNotFoundError):
        _move_into_place(staging / "missing", tmp_path, "tiny-en", staging)
    assert verify(_entry(), tmp_path) == [], "the previous install is in place again"


def test_a_manifest_path_outside_the_model_directory_is_broken(tmp_path: Path) -> None:
    entry = _entry()
    install(entry, tmp_path, _options(_hub()))
    manifest_path = tmp_path / "tiny-en" / "installed.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["files"][0]["path"] = "../other/model.bin"
    manifest_path.write_text(json.dumps(manifest))
    assert installed.status(entry, tmp_path).state == installed.State.BROKEN
    assert any("outside the model's directory" in p for p in verify(entry, tmp_path))


def test_a_cache_directory_name_is_no_model_id() -> None:
    with pytest.raises(ValueError, match="not a model id"):
        _entry(id="huggingface")


# -- licences that need an opt-in ------------------------------------------------------

NON_COMMERCIAL = {"weights": "CC-BY-NC-4.0", "terms_url": "https://hub.test/example/tiny"}


@pytest.mark.parametrize(
    ("licence", "named"),
    [
        (NON_COMMERCIAL, "its weights' licence, CC-BY-NC-4.0, does not allow commercial use"),
        ({"weights": None}, "its weights' licence is not stated"),
        ({"weights": "LicenseRef-custom"}, "LicenseRef-custom, is not one this catalogue classifies"),
        ({"weights": "MIT", "use": "non_commercial"}, "(MIT, non-commercial use)"),
    ],
)
def test_a_non_commercial_or_unknown_licence_is_refused_without_the_opt_in(
    tmp_path: Path, licence: dict[str, Any], named: str
) -> None:
    hub = _hub()
    with pytest.raises(InstallError) as refused:
        install(_entry(licence=licence), tmp_path, _options(hub, accept_licence=frozenset({"other-model"})))
    message = str(refused.value)
    assert named in message and "--accept-licence tiny-en" in message
    assert ("Read the licence at https://hub.test" in message) == ("terms_url" in licence)
    assert hub.asked == [] and not (tmp_path / "tiny-en").exists(), "refused before any download"


def test_the_opt_in_installs_and_the_manifest_records_it(tmp_path: Path) -> None:
    entry = _entry(licence=NON_COMMERCIAL)
    assert install(entry, tmp_path, _options(_hub(), accept_licence=frozenset({"tiny-en"}))) == "installed"
    manifest = json.loads((tmp_path / "tiny-en" / "installed.json").read_text())
    assert manifest["licence_accepted"] == {"model": "tiny-en", "weights": "CC-BY-NC-4.0", "use": "non_commercial"}
    assert manifest["licence"]["use"] == "non_commercial"
    assert installed.status(entry, tmp_path).ok and verify(entry, tmp_path) == []
    assert installed.require(entry, tmp_path) == tmp_path / "tiny-en", "loaded like any other model"
    hub = _hub()
    assert install(entry, tmp_path, _options(hub)) == "present", "the recorded opt-in holds"
    assert hub.asked == []
    with pytest.raises(InstallError, match="--accept-licence tiny-en"):
        install(entry, tmp_path, _options(_hub(), force=True))  # a reinstall needs it again
    accepted = frozenset({"tiny-en"})
    assert install(entry, tmp_path, _options(_hub(), force=True, accept_licence=accepted)) == "installed"
    assert installed.status(entry, tmp_path).ok


def test_a_commercial_licence_records_no_acceptance(tmp_path: Path) -> None:
    install(_entry(), tmp_path, _options(_hub()))
    assert json.loads((tmp_path / "tiny-en" / "installed.json").read_text())["licence_accepted"] is None


def test_an_install_without_the_acceptance_is_not_loaded_until_it_is_recorded(tmp_path: Path) -> None:
    """Installed while the entry was commercial (or before the rule); the catalogue now
    says non-commercial: not loaded, verify fails, the opt-in records it without a download."""
    install(_entry(), tmp_path, _options(_hub()))
    now = _entry(licence=NON_COMMERCIAL)
    found = installed.status(now, tmp_path)
    assert found.state is installed.State.UNACCEPTED
    assert "--accept-licence tiny-en tiny-en" in found.detail
    assert installed.loadable(catalogue.Catalogue({"tiny-en": now}), tmp_path, "cpu") == []
    with pytest.raises(ModelNotInstalled) as unloaded:
        installed.require(now, tmp_path)
    assert "--accept-licence tiny-en tiny-en" in str(unloaded.value)
    assert "not installed" not in str(unloaded.value) and "Install it with" not in str(unloaded.value)
    with pytest.raises(InstallError, match="--accept-licence tiny-en"):
        install(now, tmp_path, _options(_hub()))
    assert any("needs an opt-in" in p for p in verify(now, tmp_path))
    hub = _hub()
    assert install(now, tmp_path, _options(hub, accept_licence=frozenset({"tiny-en"}))) == "accepted"
    assert hub.asked == [], "nothing downloaded again"
    assert installed.status(now, tmp_path).ok and verify(now, tmp_path) == []
    manifest = json.loads((tmp_path / "tiny-en" / "installed.json").read_text())
    assert manifest["licence"]["weights"] == "CC-BY-NC-4.0" and manifest["licence_accepted"]["model"] == "tiny-en"


def test_an_acceptance_is_for_the_licence_it_named(tmp_path: Path) -> None:
    install(_entry(licence=NON_COMMERCIAL), tmp_path, _options(_hub(), accept_licence=frozenset({"tiny-en"})))
    relicensed = _entry(licence={"weights": None})
    assert installed.status(relicensed, tmp_path).state is installed.State.UNACCEPTED
    commercial_now = _entry(licence={"weights": "Apache-2.0"})
    assert installed.status(commercial_now, tmp_path).ok


def test_the_command_refuses_and_accepts_per_model(environ, tmp_path: Path, capsys, monkeypatch) -> None:
    from specivo_speech.cli import models as command
    from specivo_speech.registry import install as install_module

    environ.setenv("MODELS_DIR", str(tmp_path))
    hub = Hub({})
    monkeypatch.setattr(install_module, "urlopen", hub)
    assert command.main(["install", "voxpopuli-base-10k-fr"]) == command.EXIT_FAILED
    err = capsys.readouterr().err
    assert "voxpopuli-base-10k-fr: FAILED" in err and "CC-BY-NC-4.0, non-commercial use" in err
    assert "--accept-licence voxpopuli-base-10k-fr" in err and hub.asked == []
    hindi = ["install", "wav2vec2-large-xlsr-hindi", "--accept-licence", "voxpopuli-base-10k-fr"]
    assert command.main(hindi) == command.EXIT_FAILED
    err = capsys.readouterr().err
    assert "licence is not stated" in err, "the opt-in is per model"
    assert "warning: --accept-licence voxpopuli-base-10k-fr: that model is not being installed" in err
    entry = catalogue.cached().require("voxpopuli-base-10k-fr")
    hub.served = {f.url or "": b"x" for f in entry.artifacts[0].files}
    opted_in = ["install", "voxpopuli-base-10k-fr", "--accept-licence", "voxpopuli-base-10k-fr"]
    assert command.main(opted_in) == command.EXIT_FAILED
    assert "the catalogue pins" in capsys.readouterr().err
    assert len(hub.asked) == 1, "with the opt-in it downloads (the fake bytes then fail the sha256)"


def test_the_list_shows_the_licence_and_its_class(environ, tmp_path: Path, capsys) -> None:
    from specivo_speech.cli import models as command

    environ.setenv("MODELS_DIR", str(tmp_path))
    assert command.main(["list", "--json", "--kind", "aligner"]) == 0
    rows = {m["id"]: m for m in json.loads(capsys.readouterr().out)["models"]}
    assert (rows["voxpopuli-base-10k-de"]["licence"], rows["voxpopuli-base-10k-de"]["licence_use"]) == (
        "CC-BY-NC-4.0",
        "non_commercial",
    )
    assert (rows["wav2vec2-xls-r-300m-hebrew"]["licence"], rows["wav2vec2-xls-r-300m-hebrew"]["licence_use"]) == (
        None,
        "unknown",
    )
    assert rows["wav2vec2-large-xlsr-53-th"]["licence_use"] == "commercial"
    assert command.main(["list", "--kind", "aligner"]) == 0
    table = capsys.readouterr().out
    vox = next(line for line in table.splitlines() if line.startswith("voxpopuli-base-10k-fr"))
    assert "CC-BY-NC-4.0" in vox and "non_commercial" in vox
    assert "not stated" in next(line for line in table.splitlines() if line.startswith("wav2vec2-large-xlsr-hindi"))
    assert "only with --accept-licence MODEL_ID" in table


def test_a_stale_opt_in_model_reinstalls_with_the_opt_in_recorded(tmp_path: Path) -> None:
    accepted = frozenset({"tiny-en"})
    install(_entry(licence=NON_COMMERCIAL), tmp_path, _options(_hub(), accept_licence=accepted))
    newer_files = {**FILES, "model.bin": b"newer weights"}
    newer = _entry(newer_files, licence=NON_COMMERCIAL)
    assert installed.status(newer, tmp_path).state is installed.State.STALE
    with pytest.raises(InstallError, match="--accept-licence tiny-en"):
        install(newer, tmp_path, _options(_hub(newer_files)))
    assert install(newer, tmp_path, _options(_hub(newer_files), accept_licence=accepted)) == "installed"
    manifest = json.loads((tmp_path / "tiny-en" / "installed.json").read_text())
    assert manifest["licence_accepted"]["model"] == "tiny-en" and installed.status(newer, tmp_path).ok


def test_recording_an_acceptance_takes_the_install_lock(tmp_path: Path) -> None:
    from specivo_speech.registry.install import _exclusive

    install(_entry(), tmp_path, _options(_hub()))
    now, accepted = _entry(licence=NON_COMMERCIAL), frozenset({"tiny-en"})
    with _exclusive(tmp_path, "tiny-en"), pytest.raises(InstallError, match="another install of it is running"):
        install(now, tmp_path, _options(_hub(), accept_licence=accepted))
    assert installed.status(now, tmp_path).state is installed.State.UNACCEPTED, "nothing written"
    assert install(now, tmp_path, _options(_hub(), accept_licence=accepted)) == "accepted"
    assert not list((tmp_path / "tiny-en").glob("*.part"))


def test_the_installed_list_shows_unaccepted_models(environ, tmp_path: Path, capsys) -> None:
    from specivo_speech.cli import models as command

    environ.setenv("MODELS_DIR", str(tmp_path))
    vox = catalogue.cached().require("voxpopuli-base-10k-fr")
    target = tmp_path / vox.id
    target.mkdir()
    manifest = {"manifest_version": 1, "id": vox.id, "source_files": installed.pins(vox), "files": []}
    (target / installed.MANIFEST).write_text(json.dumps(manifest))  # installed before the rule
    assert command.main(["list", "--installed", "--json", "--kind", "aligner"]) == 0
    rows = json.loads(capsys.readouterr().out)["models"]
    assert [(r["id"], r["state"]) for r in rows] == [(vox.id, "unaccepted")]

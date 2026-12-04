"""Install and verify models: download the pinned files into ``MODELS_DIR/<id>/``.

``install`` downloads every pinned file of an entry (a hub repository at its commit, or
URLs), checks each file's size and sha256 while it streams, and converts the files when
the entry says so (a Transformers Whisper checkpoint into CTranslate2's format, quantized
for the device: ``int8`` on CPU, ``float16`` on CUDA; offline, without the token). Then
it writes the manifest (``installed.json``) and moves the result into place by rename,
so a worker never sees half a model. A download that does not match is deleted and the
install fails. One install of a model runs at a time (a lock file in the staging
directory).

Downloads go to ``MODELS_DIR/.staging/<id>/`` first; a file already there with the right
checksum (an interrupted install) is not downloaded again.

Models whose weights' licence is ``non_commercial`` or ``unknown`` (the catalogue's
``licence.use``) are installed only with ``--accept-licence <id>``, one per model: the
operator confirms that the licence allows their use. The manifest records the acceptance
(model id, licence id and class); a model installed without it is not loaded. For a model
already installed, ``--accept-licence`` records it without downloading again.

Gated models (the catalogue marks them) need the operator to accept the terms on the hub,
``--accept-terms <id>`` on the command line, and a hub token in ``HF_TOKEN`` for that one
command. The token is sent only to the hub, never to the address it redirects to, and is
never stored.

``verify`` re-hashes the installed files against the manifest and the catalogue.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import urllib.request
from collections.abc import Callable, Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Protocol
from urllib.parse import quote

from specivo_speech.registry.catalogue import Artifact, ArtifactFile, Conversion, ModelEntry
from specivo_speech.registry.installed import (
    MANIFEST,
    MANIFEST_VERSION,
    State,
    acceptance,
    bundled,
    listed_file,
    manifest_path,
    model_dir,
    package_file,
    pins,
    read_manifest,
    status,
)

HUB_URL = "https://huggingface.co"
STAGING = ".staging"
_CHUNK = 1024 * 1024
_USER_AGENT = "specivo-speech-models"
_TIMEOUT_SECS = 60


class InstallError(RuntimeError):
    """An install failed (the message says why and what to do)."""


class Opener(Protocol):
    """Opens a URL for reading; ``secret_headers`` go to that URL only, never to a redirect."""

    def __call__(self, url: str, secret_headers: dict[str, str]) -> AbstractContextManager[IO[bytes]]: ...


def urlopen(url: str, secret_headers: dict[str, str]) -> AbstractContextManager[IO[bytes]]:
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    for name, value in secret_headers.items():
        request.add_unredirected_header(name, value)
    return urllib.request.urlopen(request, timeout=_TIMEOUT_SECS)


Converter = Callable[[Path, Path, str, tuple[str, ...]], None]


def convert_ctranslate2(source: Path, target: Path, quantization: str, copy_files: tuple[str, ...]) -> None:
    """A Transformers Whisper checkpoint in ``source`` to CTranslate2 in ``target``.
    Loaded as float16 (half the memory of float32; the weights are stored so)."""
    from ctranslate2.converters import TransformersConverter

    converter = TransformersConverter(
        str(source), copy_files=list(copy_files), load_as_float16=True, low_cpu_mem_usage=True
    )
    converter.convert(str(target), quantization=quantization, force=True)


@dataclass
class InstallOptions:
    device: str = "cpu"
    token: str | None = field(default=None, repr=False)
    accept_terms: frozenset[str] = frozenset()
    # Models whose non-commercial or unknown licence the operator accepted.
    accept_licence: frozenset[str] = frozenset()
    force: bool = False
    hub_url: str = HUB_URL
    opener: Opener | None = None  # None: ``urlopen``
    converter: Converter = convert_ctranslate2
    report: Callable[[str], None] = print
    # After a model of an aligner is installed: NLTK's sentence splitter (WhisperX's
    # alignment needs it) into MODELS_DIR/nltk_data.
    aligner_support: Callable[[], str] | None = None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _matches(path: Path, pinned: ArtifactFile) -> bool:
    return path.is_file() and path.stat().st_size == pinned.size and sha256_file(path) == pinned.sha256


def _url(artifact: Artifact, pinned: ArtifactFile, hub_url: str) -> str:
    if artifact.source == "url":
        return pinned.url or ""
    return f"{hub_url.rstrip('/')}/{artifact.repo}/resolve/{artifact.revision}/{quote(pinned.path)}"


def download(url: str, target: Path, pinned: ArtifactFile, options: InstallOptions, secret: dict[str, str]) -> None:
    """Stream ``url`` into ``target``, checking size and sha256; nothing is left on a mismatch."""
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    digest, size = hashlib.sha256(), 0
    try:
        opener = options.opener or urlopen
        with opener(url, secret) as response, open(part, "wb") as out:
            for chunk in iter(lambda: response.read(_CHUNK), b""):
                size += len(chunk)
                if size > pinned.size:
                    raise InstallError(f"{pinned.path}: larger than the pinned {pinned.size} bytes")
                digest.update(chunk)
                out.write(chunk)
        if size != pinned.size or digest.hexdigest() != pinned.sha256:
            raise InstallError(
                f"{pinned.path}: downloaded {size} bytes with sha256 {digest.hexdigest()}, "
                f"the catalogue pins {pinned.size} bytes with sha256 {pinned.sha256}"
            )
    except InstallError:
        part.unlink(missing_ok=True)
        raise
    except Exception as exc:
        part.unlink(missing_ok=True)
        raise InstallError(f"{pinned.path}: download failed: {exc}") from exc
    part.replace(target)


def _secret(artifact: Artifact, options: InstallOptions) -> dict[str, str]:
    if artifact.source == "huggingface" and options.token:
        return {"Authorization": f"Bearer {options.token}"}
    return {}


def _check_terms(entry: ModelEntry, options: InstallOptions) -> None:
    if not entry.gated:
        return
    terms = entry.licence.terms_url or "its page on the model hub"
    if entry.id not in options.accept_terms:
        raise InstallError(
            f"{entry.id} is gated: accept its terms at {terms} with your hub account, then install it with "
            f"--accept-terms {entry.id} and HF_TOKEN set (for this command only)."
        )
    if not options.token:
        raise InstallError(f"{entry.id} is gated: set HF_TOKEN (a token of the account that accepted the terms).")


def _check_licence(entry: ModelEntry, options: InstallOptions) -> None:
    if not entry.licence.needs_opt_in or entry.id in options.accept_licence:
        return
    read = f"Read the licence at {entry.licence.terms_url}; if" if entry.licence.terms_url else "If"
    raise InstallError(
        f"{entry.id}: {entry.licence.refusal()} ({entry.licence.describe()}). {read} it allows your use, "
        f"install it with --accept-licence {entry.id}."
    )


def _fetch(entry: ModelEntry, files_dir: Path, options: InstallOptions) -> None:
    for artifact in entry.artifacts:
        secret = _secret(artifact, options)
        for pinned in artifact.files:
            target = files_dir / pinned.path
            if _matches(target, pinned):
                options.report(f"{entry.id}: {pinned.path} present")
                continue
            options.report(f"{entry.id}: {pinned.path} downloading ({_mb(pinned.size)})")
            download(_url(artifact, pinned, options.hub_url), target, pinned, options, secret)


def _mb(size: int) -> str:
    return f"{size / 1_000_000:,.1f} MB"


def _hashed(root: Path) -> list[dict[str, Any]]:
    """Every file under ``root`` (but the manifest), with size and sha256, sorted."""
    out = []
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        relative = path.relative_to(root).as_posix()
        if relative != MANIFEST:
            out.append({"path": relative, "size": path.stat().st_size, "sha256": sha256_file(path)})
    return out


def _conversion(entry: ModelEntry) -> Conversion | None:
    return next((a.convert for a in entry.artifacts if a.convert is not None), None)


def _converted(entry: ModelEntry, conversion: Conversion, staging: Path, options: InstallOptions) -> tuple[Path, dict]:
    quantization = conversion.quantization.get(options.device)
    if quantization is None:
        raise InstallError(f"{entry.id}: the catalogue has no quantization for device {options.device}")
    out = staging / "converted"
    shutil.rmtree(out, ignore_errors=True)
    options.report(f"{entry.id}: converting to CTranslate2 ({quantization}); this takes a while and much memory")
    try:
        with _offline():  # the conversion reads local files only; no hub call, no token
            options.converter(staging / "files", out, quantization, conversion.copy_files)
    except Exception as exc:
        shutil.rmtree(out, ignore_errors=True)
        raise InstallError(f"{entry.id}: the conversion to CTranslate2 failed: {exc}") from exc
    return out, {"to": conversion.to, "quantization": quantization, "device": options.device}


@contextmanager
def _offline() -> Generator[None]:
    saved = {name: os.environ.pop(name, None) for name in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN")}
    previous = os.environ.get("HF_HUB_OFFLINE")
    os.environ["HF_HUB_OFFLINE"] = "1"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("HF_HUB_OFFLINE", None)
        else:
            os.environ["HF_HUB_OFFLINE"] = previous
        os.environ.update({k: v for k, v in saved.items() if v is not None})


def _manifest(entry: ModelEntry, files: list[dict], conversion: dict | None) -> dict[str, Any]:
    return {
        "manifest_version": MANIFEST_VERSION,
        "id": entry.id,
        "label": entry.label,
        "kind": entry.kind,
        "revisions": [a.revision for a in entry.artifacts],
        "source_files": pins(entry),
        "files": files,
        "conversion": conversion,
        "licence": entry.licence.model_dump(mode="json"),
        "licence_accepted": acceptance(entry) if entry.licence.needs_opt_in else None,
        "installed_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def _record_acceptance(entry: ModelEntry, models_dir: Path) -> None:
    """Record the licence acceptance in the manifest of a model installed without it:
    checked again under the install lock, written beside it, then one rename."""
    with _exclusive(models_dir, entry.id):
        found = status(entry, models_dir)
        manifest = read_manifest(models_dir, entry.id)
        if found.state is not State.UNACCEPTED or manifest is None:
            raise InstallError(f"{entry.id}: its install changed meanwhile ({found.state}); install it again")
        manifest["licence"] = entry.licence.model_dump(mode="json")
        manifest["licence_accepted"] = acceptance(entry)
        target = manifest_path(models_dir, entry.id)
        part = target.with_name(target.name + ".part")
        try:
            with open(part, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(manifest, indent=1))
                fh.flush()
                os.fsync(fh.fileno())
            part.replace(target)
        finally:
            part.unlink(missing_ok=True)


def _move_into_place(content: Path, models_dir: Path, model_id: str, staging: Path) -> None:
    """A first install is one rename. A reinstall moves the old directory aside first
    (a worker loading meanwhile sees the model missing: a transient failure) and puts it
    back when the second rename fails."""
    final = model_dir(models_dir, model_id)
    old = staging.with_name(staging.name + ".old")
    shutil.rmtree(old, ignore_errors=True)
    had_old = final.exists()
    if had_old:
        final.replace(old)
    try:
        content.replace(final)
    except OSError:
        if had_old:
            old.replace(final)
        raise
    shutil.rmtree(old, ignore_errors=True)
    shutil.rmtree(staging, ignore_errors=True)


def _only_pinned(entry: ModelEntry, files_dir: Path) -> None:
    """Remove what is not a pinned file (a ``.part`` of an interrupted download, a file
    of an older catalogue entry): the manifest lists the model's files only."""
    wanted = {files_dir / f["path"] for f in pins(entry)}
    for path in sorted(files_dir.rglob("*"), reverse=True):
        if path.is_file() and path not in wanted:
            path.unlink()
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()


@contextmanager
def _exclusive(models_dir: Path, model_id: str) -> Generator[None]:
    """One install of a model at a time (two would share its staging directory)."""
    import fcntl

    lock_dir = models_dir / STAGING
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / f"{model_id}.lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InstallError(f"{model_id}: another install of it is running") from None
        yield


def _install_bundled(entry: ModelEntry, options: InstallOptions) -> str:
    problems = verify(entry, Path())
    if problems:
        raise InstallError(f"{entry.id}: {'; '.join(problems)} (it ships inside a Python package; reinstall that)")
    return "bundled"


def install(entry: ModelEntry, models_dir: Path, options: InstallOptions) -> str:
    """Install ``entry`` into ``models_dir``; returns ``present``, ``installed``,
    ``accepted`` (installed before, the licence acceptance recorded now) or ``bundled``.
    Raises ``InstallError``."""
    if entry.location != "local":
        raise InstallError(f"{entry.id} runs remotely: there is nothing to install")
    if bundled(entry):  # never an opt-in licence (the catalogue refuses that)
        return _install_bundled(entry, options)
    found = status(entry, models_dir).state
    if not options.force and found is State.INSTALLED:  # an opt-in was recorded then
        _support(entry, options)
        return "present"
    _check_licence(entry, options)
    if not options.force and found is State.UNACCEPTED:
        _record_acceptance(entry, models_dir)
        _support(entry, options)
        return "accepted"
    _check_terms(entry, options)
    with _exclusive(models_dir, entry.id):
        _install_files(entry, models_dir, options)
    _support(entry, options)
    return "installed"


def _install_files(entry: ModelEntry, models_dir: Path, options: InstallOptions) -> None:
    staging = models_dir / STAGING / entry.id
    files_dir = staging / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    _fetch(entry, files_dir, options)
    _only_pinned(entry, files_dir)
    conversion = _conversion(entry)
    content, converted = (files_dir, None) if conversion is None else _converted(entry, conversion, staging, options)
    files = _hashed(content)
    (content / MANIFEST).write_text(json.dumps(_manifest(entry, files, converted), indent=1), encoding="utf-8")
    _move_into_place(content, models_dir, entry.id, staging)


def _support(entry: ModelEntry, options: InstallOptions) -> None:
    if entry.kind == "aligner" and options.aligner_support is not None:
        options.report(f"{entry.id}: NLTK punkt_tab {options.aligner_support()}")


# -- verify ----------------------------------------------------------------------


def _verify_bundled(entry: ModelEntry) -> list[str]:
    problems = []
    for artifact in entry.artifacts:
        for pinned in artifact.files:
            where = package_file(artifact, pinned.path)
            if where is None:
                problems.append(f"package {artifact.package} is not installed")
            elif not _matches(where, pinned):
                problems.append(f"{pinned.path} in the installed package does not match its pinned sha256")
    return problems


def _verify_files(entry: ModelEntry, models_dir: Path, manifest: dict[str, Any]) -> Iterator[str]:
    base = model_dir(models_dir, entry.id)
    listed = manifest.get("files") or []
    for item in listed:
        path = listed_file(base, item)
        if path is None:
            yield f"the manifest lists a path outside the model's directory: {item.get('path')}"
        elif not path.is_file():
            yield f"{item.get('path')} is missing"
        elif path.stat().st_size != item.get("size") or sha256_file(path) != item.get("sha256"):
            yield f"{item.get('path')} does not match the sha256 in the manifest"
    if manifest.get("conversion") is None:
        pinned = {(p["path"], p["size"], p["sha256"]) for p in pins(entry)}
        recorded = {(i.get("path"), i.get("size"), i.get("sha256")) for i in listed}
        if not pinned <= recorded:
            yield "the manifest's files are not the catalogue's pinned files"


def verify(entry: ModelEntry, models_dir: Path) -> list[str]:
    """Re-hash ``entry``'s installed files; the problems found (empty: verified)."""
    if bundled(entry):
        return _verify_bundled(entry)
    found = status(entry, models_dir)
    if found.state is State.MISSING:
        return [f"not installed (no {manifest_path(models_dir, entry.id)})"]
    if found.state is State.STALE:
        return [found.detail]
    manifest = read_manifest(models_dir, entry.id) or {}
    problems = list(_verify_files(entry, models_dir, manifest))
    if found.state is State.UNACCEPTED:  # the files may be fine; it is still not loaded
        problems.append(found.detail)
    return problems

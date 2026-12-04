"""``specivo-speech models``: the catalogue, and the models installed in ``MODELS_DIR``.

    specivo-speech models list [--kind KIND] [--installed] [--json]
    specivo-speech models install MODEL_ID... [--device cpu|cuda|mps] [--accept-licence MODEL_ID]...
                                  [--accept-terms MODEL_ID]... [--force]
    specivo-speech models verify [MODEL_ID...]

``install`` downloads the pinned files (checksummed) into ``MODELS_DIR/<id>/`` and
writes its manifest; it always needs write access to the directory, whatever
``MODELS_READ_ONLY`` says (workers only read it). ``verify`` re-hashes installed files
against the manifest and the catalogue: without ids, every installed model. ``list``
shows each model's weights licence and its use class, and its state here: installed, and
loadable (adapter importable, device listed in the catalogue).

A model whose weights' licence is ``non_commercial`` or ``unknown`` installs only with
``--accept-licence <id>`` (per model): the operator confirms the licence allows their use.

Exit codes: 0 done, 1 a model failed (the others still run), 2 a usage or configuration
error (unknown id, unusable models directory, invalid catalogue).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

EXIT_FAILED = 1
EXIT_USAGE = 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="specivo-speech models",
        description="The model catalogue and the models installed in MODELS_DIR. Settings come from the "
        "environment: MODELS_DIR, MODELS_OVERLAY_DIR, DEVICE, HF_TOKEN (gated models, install only), HF_ENDPOINT.",
    )
    sub = parser.add_subparsers(dest="action", required=True, metavar="{list,install,verify}")
    listing = sub.add_parser("list", help="the catalogue and what is installed here")
    listing.add_argument(
        "--kind",
        choices=("recognizer", "aligner", "diarizer", "vad", "language_id", "punctuator"),
        help="only this kind",
    )
    listing.add_argument(
        "--installed", action="store_true", help="only models with files here (also stale, broken or unaccepted)"
    )
    listing.add_argument("--json", action="store_true", help="one JSON document instead of a table")
    install = sub.add_parser("install", help="download (and convert) models into MODELS_DIR, checksummed")
    install.add_argument("models", nargs="+", metavar="MODEL_ID")
    install.add_argument(
        "--device",
        choices=("cpu", "cuda", "mps"),
        help="the device the models will run on; chooses the quantization of a converted model (default: DEVICE)",
    )
    install.add_argument(
        "--accept-licence",
        action="append",
        default=[],
        metavar="MODEL_ID",
        help="install this model although its weights' licence is non-commercial or unknown: you checked "
        "that the licence allows your use; repeat per model",
    )
    install.add_argument(
        "--accept-terms",
        action="append",
        default=[],
        metavar="MODEL_ID",
        help="you accepted the terms of this gated model on the hub (needs HF_TOKEN); repeat per model",
    )
    install.add_argument("--force", action="store_true", help="install again even when installed")
    verify = sub.add_parser("verify", help="re-hash installed files against the manifest and the catalogue")
    verify.add_argument("models", nargs="*", metavar="MODEL_ID", help="default: every installed model")
    return parser


def main(argv: Sequence[str]) -> int:
    args = _parser().parse_args(list(argv))
    from specivo_speech.core import models_dir
    from specivo_speech.core.settings import load_engine_settings
    from specivo_speech.registry import catalogue

    settings = load_engine_settings()
    found = catalogue.load(settings.models_overlay_dir)
    if args.action == "list":
        return _list(found, settings.models_dir, args)
    unknown = [m for m in args.models if m not in found]
    if unknown:
        print(f"unknown model ids: {', '.join(unknown)} (see `specivo-speech models list`)", file=sys.stderr)
        return EXIT_USAGE
    # Before any ML import (a conversion imports transformers): the caches under MODELS_DIR.
    root = models_dir.prepare(settings, writable=args.action == "install")
    if args.action == "install":
        return _install(found, root, args, settings)
    return _verify(found, root, args.models)


def _device(given: str | None) -> str:
    if given:
        return given
    from specivo_speech.core.settings import load_daemon_settings

    return load_daemon_settings().device


def _install(found: Any, root: Path, args: argparse.Namespace, settings: Any) -> int:
    from specivo_speech.core import models_dir
    from specivo_speech.registry.install import InstallError, InstallOptions, install

    options = InstallOptions(
        device=_device(args.device),
        token=settings.hf_token_value(),
        accept_terms=frozenset(args.accept_terms),
        accept_licence=frozenset(args.accept_licence),
        force=args.force,
        hub_url=settings.hf_endpoint,
        aligner_support=lambda: models_dir.ensure_punkt(settings, download=True),
    )
    for model_id in sorted(set(args.accept_licence) - set(args.models)):
        print(f"warning: --accept-licence {model_id}: that model is not being installed", file=sys.stderr)
    failures = 0
    for model_id in dict.fromkeys(args.models):
        try:
            print(f"{model_id}: {install(found.require(model_id), root, options)}")
        except (InstallError, OSError, RuntimeError) as exc:  # RuntimeError: the aligner's NLTK data
            print(f"{model_id}: FAILED: {exc}", file=sys.stderr)
            failures += 1
    return EXIT_FAILED if failures else 0


def _verify(found: Any, root: Path, ids: list[str]) -> int:
    from specivo_speech.registry import installed
    from specivo_speech.registry.install import verify

    if not ids:
        ids = [e.id for e in found if installed.status(e, root).state is not installed.State.MISSING]
        if not ids:
            print(f"no model is installed in {root}")
            return 0
    failures = 0
    for model_id in ids:
        problems = verify(found.require(model_id), root)
        if problems:
            failures += 1
            print(f"{model_id}: FAILED: {'; '.join(problems)}", file=sys.stderr)
        else:
            print(f"{model_id}: verified")
    return EXIT_FAILED if failures else 0


def _rows(found: Any, root: Path, kind: str | None, only_installed: bool) -> list[dict[str, Any]]:
    from specivo_speech.registry import installed

    rows = []
    for entry in found:
        if kind and entry.kind != kind:
            continue
        state = installed.status(entry, root)
        if only_installed and state.state is installed.State.MISSING:
            continue
        rows.append(
            {
                "id": entry.id,
                "kind": entry.kind,
                "tier": entry.tier,
                "languages": list(entry.languages),
                "size_bytes": entry.size(),
                "licence": entry.licence.weights,
                "licence_use": entry.licence.use,
                "gated": entry.gated,
                "state": str(state.state),
                "adapter_installed": installed.adapter_available(entry),
            }
        )
    return rows


def _languages(codes: list[str]) -> str:
    return ",".join(codes) if len(codes) <= 4 else f"{len(codes)} languages"


def _list(found: Any, root: Path, args: argparse.Namespace) -> int:
    rows = _rows(found, root, args.kind, args.installed)
    if args.json:
        print(json.dumps({"models_dir": str(root), "models": rows}, indent=1))
        return 0
    print(f"{'id':40} {'kind':10} {'tier':8} {'size':>9}  {'licence':13} {'use':14} {'state':11} languages")
    for r in rows:
        size = f"{r['size_bytes'] / 1e9:.2f} GB" if r["size_bytes"] else "bundled"
        state = r["state"] if r["adapter_installed"] else f"{r['state']}*"
        print(
            f"{r['id']:40} {r['kind']:10} {r['tier']:8} {size:>9}  {r['licence'] or 'not stated':13} "
            f"{r['licence_use']:14} {state:11} {_languages(r['languages'])}"
        )
    if any(not r["adapter_installed"] for r in rows):
        print("* its adapter's library is not installed in this image: it cannot load here")
    if any(r["licence_use"] != "commercial" for r in rows):
        print("non_commercial and unknown models install only with --accept-licence MODEL_ID (see MODELS.md)")
    return 0

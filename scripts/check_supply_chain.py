"""Supply-chain checks of the repository: what is installed or run is pinned.

    python scripts/check_supply_chain.py [--root DIR]

Fails (exit 1, one line per finding) when:

- a package in ``uv.lock`` from a registry has a distribution without a ``sha256`` hash,
  or no distribution at all; a git source is not pinned to a full commit; any other
  source (a URL, a path) appears, except the project itself (editable ``.``);
- a ``uses:`` in ``.github/workflows/*.yml`` is not pinned to a full 40-hex commit
  (local ``./`` workflows and ``docker://`` images with a digest are fine);
- a base image of the ``Dockerfile`` (``ARG *_IMAGE=`` defaults and ``FROM`` lines that
  name an image) is not pinned by ``@sha256:`` digest;
- a line of ``tests/sandbox-requirements.txt`` (pytest for ``make sandbox-test``) is not a
  package of ``uv.lock`` at its version with one of its wheels' hashes.

Whether ``uv.lock`` matches ``pyproject.toml`` is ``uv lock --check`` (the CI job and
``make supply-chain`` run both). Standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

_SHA = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT = re.compile(r"#[0-9a-f]{40}$")
_USES = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)")
_PINNED_ACTION = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


def _source_finding(name: str, source: dict) -> str | None:
    """Why a package's source is not acceptable, or None (a registry, a pinned git commit,
    the project itself)."""
    if "editable" in source or "virtual" in source:
        if source.get("editable", source.get("virtual")) != ".":
            return f"uv.lock: {name}: a local source other than the project"
        return None
    if "git" in source:
        return None if _COMMIT.search(source["git"]) else f"uv.lock: {name}: git source not pinned to a full commit"
    if "registry" not in source:
        return f"uv.lock: {name}: source {sorted(source)} is neither a registry nor a pinned git commit"
    return None


def _hash_findings(name: str, package: dict) -> list[str]:
    dists = [package["sdist"]] if "sdist" in package else []
    dists += package.get("wheels", [])
    if not dists:
        return [f"uv.lock: {name}: no distribution recorded"]
    return [
        f"uv.lock: {name}: {d.get('url', '?')} has no sha256 hash"
        for d in dists
        if not _SHA.match(str(d.get("hash", "")))
    ]


def lock_findings(lock: dict) -> list[str]:
    found: list[str] = []
    for package in lock.get("package", []):
        name = f"{package.get('name')} {package.get('version', '')}".strip()
        source = package.get("source", {})
        problem = _source_finding(name, source)
        if problem:
            found.append(problem)
        elif "registry" in source:
            found += _hash_findings(name, package)
    return found


def workflow_findings(path: Path) -> list[str]:
    found: list[str] = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        match = _USES.match(line)
        if not match:
            continue
        ref = match.group(1).strip("'\"")
        if ref.startswith("./"):
            continue
        if ref.startswith("docker://"):
            if not _DIGEST.search(ref):
                found.append(f"{path.name}:{number}: {ref} is not pinned by digest")
            continue
        if not _PINNED_ACTION.match(ref):
            found.append(f"{path.name}:{number}: {ref} is not pinned to a full commit")
    return found


def _arg_finding(number: int, words: list[str]) -> str | None:
    name, _, value = words[1].partition("=")
    if name.endswith("_IMAGE") and not _DIGEST.search(value):
        return f"Dockerfile:{number}: {name} is not pinned by digest"
    return None


def _from_finding(number: int, words: list[str], stages: set[str]) -> str | None:
    image = next(w for w in words[1:] if not w.startswith("--"))
    if len(words) >= 4 and words[-2].upper() == "AS":
        stages.add(words[-1])
    if image.startswith("${") or image in stages or image == "scratch":
        return None  # an ARG (checked on its own line), an earlier stage, or nothing
    return None if _DIGEST.search(image) else f"Dockerfile:{number}: {image} is not pinned by digest"


def dockerfile_findings(path: Path) -> list[str]:
    found: list[str] = []
    stages: set[str] = set()
    for number, line in enumerate(path.read_text().splitlines(), 1):
        words = line.split()
        keyword = words[0].upper() if words else ""
        problem = None
        if keyword == "ARG" and len(words) > 1 and "=" in words[1]:
            problem = _arg_finding(number, words)
        elif keyword == "FROM" and len(words) > 1:
            problem = _from_finding(number, words, stages)
        if problem:
            found.append(problem)
    return found


def requirements_findings(path: Path, lock: dict) -> list[str]:
    known = {
        f"{package.get('name')}=={package.get('version')} --hash={wheel.get('hash')}"
        for package in lock.get("package", [])
        for wheel in package.get("wheels", [])
    }
    return [
        f"{path.name}:{number}: {line.split()[0]} is not uv.lock's version with a wheel's hash"
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if line.strip() and not line.startswith("#") and line.strip() not in known
    ]


def findings(root: Path) -> list[str]:
    lock = tomllib.loads((root / "uv.lock").read_text())
    found = lock_findings(lock)
    requirements = root / "tests" / "sandbox-requirements.txt"
    if requirements.exists():
        found += requirements_findings(requirements, lock)
    for path in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        found += workflow_findings(path)
    dockerfile = root / "Dockerfile"
    if dockerfile.exists():
        found += dockerfile_findings(dockerfile)
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    found = findings(args.root)
    for line in found:
        print(line)
    if found:
        print(f"{len(found)} supply-chain finding(s)", file=sys.stderr)
        return 1
    print("supply chain: lock hashes, action pins and image digests ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Licences of the locked dependencies: the licence check and THIRD-PARTY-NOTICES.md.

    python scripts/third_party.py check            # the licence check (exit 1 on a finding)
    python scripts/third_party.py notices          # write THIRD-PARTY-NOTICES.md
    python scripts/third_party.py notices --check  # exit 1 when the file is not current

Both read ``uv.lock`` and ``scripts/licences.toml`` (the recorded SPDX expression of every locked
package, the allowlist and its named exceptions). The notices and every finding below but the last
depend on nothing else, so they are the same on every machine; the last one compares the
installed packages, so it covers only what the environment installed (in CI, the Linux set of the
lint job). ``check`` fails when:

- a package in ``uv.lock`` has no licence recorded, or a recorded package is no longer locked;
- a recorded expression does not parse, or is not allowed: every licence joined by ``AND`` must
  be on the allowlist, and one side of each ``OR``;
- ``scripts/licences.toml`` names one package twice (names compare as PEP 503 normalises them);
- a package outside the allowlist is not named by an exception with exactly its expression, or
  an exception names a package that is not locked;
- an installed distribution at the locked version declares a ``License-Expression`` in its
  metadata that differs from the recorded expression, other than by licences the recorded one adds
  with ``AND`` (a licence changed on an upgrade).

Needs ``packaging`` (installed with the dev tools) to evaluate uv.lock's markers.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import re
import sys
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from packaging.markers import Marker

ROOT = Path(__file__).resolve().parents[1]
NOTICES = "THIRD-PARTY-NOTICES.md"
POLICY = "scripts/licences.toml"

_TOKEN = re.compile(r"\(|\)|[A-Za-z0-9.+:-]+")


def normalise(name: str) -> str:
    """The package name as uv.lock writes it (PEP 503)."""
    return re.sub(r"[-_.]+", "-", name).lower()


# --------------------------------------------------------------------------------------------
# SPDX expressions
# --------------------------------------------------------------------------------------------


class ExpressionError(ValueError):
    """An SPDX expression this checker cannot read."""


@dataclass
class _Parser:
    """Recursive descent over ``or_expr := and_expr (OR and_expr)*``,
    ``and_expr := atom (AND atom)*``, ``atom := '(' or_expr ')' | id [WITH id]``.

    The result is a nested tuple: ``("or", [...])``, ``("and", [...])`` or ``("id", name)``.
    """

    tokens: list[str]
    pos: int = 0

    def peek(self) -> str | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self) -> str:
        token = self.peek()
        if token is None:
            raise ExpressionError("unexpected end")
        self.pos += 1
        return token

    def or_expr(self) -> tuple:
        terms = [self.and_expr()]
        while self.peek() == "OR":
            self.take()
            terms.append(self.and_expr())
        return terms[0] if len(terms) == 1 else ("or", terms)

    def and_expr(self) -> tuple:
        terms = [self.atom()]
        while self.peek() == "AND":
            self.take()
            terms.append(self.atom())
        return terms[0] if len(terms) == 1 else ("and", terms)

    def atom(self) -> tuple:
        token = self.take()
        if token == "(":
            inner = self.or_expr()
            if self.take() != ")":
                raise ExpressionError("missing )")
            return inner
        if token in {")", "AND", "OR", "WITH"}:
            raise ExpressionError(f"unexpected {token}")
        if self.peek() == "WITH":
            self.take()
            token = f"{token} WITH {self.take()}"
        return ("id", token)


def parse(expression: str) -> tuple:
    tokens = _TOKEN.findall(expression)
    if "".join(tokens) != re.sub(r"\s+", "", expression) or not tokens:
        raise ExpressionError(f"cannot read {expression!r}")
    parser = _Parser(tokens)
    tree = parser.or_expr()
    if parser.peek() is not None:
        raise ExpressionError(f"unexpected {parser.peek()} in {expression!r}")
    return tree


def allowed(tree: tuple, ids: frozenset[str]) -> bool:
    kind, value = tree
    if kind == "id":
        return value in ids
    results = (allowed(term, ids) for term in value)
    return all(results) if kind == "and" else any(results)


# --------------------------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Exception_:
    packages: tuple[str, ...]
    licence: str
    reason: str


@dataclass(frozen=True)
class Policy:
    families: dict[str, list[str]]
    exceptions: tuple[Exception_, ...]
    packages: dict[str, str]
    bundled: dict[str, str]
    system: tuple[dict[str, str], ...]

    @property
    def allowed_ids(self) -> frozenset[str]:
        return frozenset(i for ids in self.families.values() for i in ids)

    duplicates: tuple[str, ...] = ()

    def exception_for(self, name: str) -> Exception_ | None:
        return next((e for e in self.exceptions if name in e.packages), None)


def _exception(item: dict) -> Exception_:
    packages = tuple(normalise(name) for name in item["packages"])
    return Exception_(packages, item["licence"], " ".join(item["reason"].split()))


def load_policy(root: Path) -> Policy:
    data = tomllib.loads((root / POLICY).read_text())
    names = [normalise(k) for k in data["packages"]]
    return Policy(
        families=data["allow"],
        exceptions=tuple(_exception(e) for e in data.get("exception", [])),
        duplicates=tuple(sorted({n for n in names if names.count(n) > 1})),
        packages={normalise(k): v for k, v in data["packages"].items()},
        bundled={normalise(k): " ".join(v.split()) for k, v in data.get("bundled", {}).items()},
        system=tuple(data.get("system", [])),
    )


@dataclass
class Locked:
    """The packages of uv.lock: versions by name, and which extras of the project reach each."""

    project: str
    versions: dict[str, list[str]] = field(default_factory=dict)
    extras: dict[str, set[str]] = field(default_factory=dict)


# A node of the dependency graph: a package at one version, alone (None) or with one extra.
_Node = tuple[str, str, str | None]

# The platforms the extras column considers: a dependency counts when its marker holds on any.
# Every marker variable is given, so the host's own interpreter never fills one in.
_PYTHON = {
    "implementation_name": "cpython",
    "implementation_version": "3.13.0",
    "platform_python_implementation": "CPython",
    "platform_release": "",
    "platform_version": "",
    "python_version": "3.13",
    "python_full_version": "3.13.0",
}
_PLATFORMS = (
    {"os_name": "posix", "sys_platform": "linux", "platform_system": "Linux", "platform_machine": "x86_64"},
    {"os_name": "posix", "sys_platform": "linux", "platform_system": "Linux", "platform_machine": "aarch64"},
    {"os_name": "posix", "sys_platform": "darwin", "platform_system": "Darwin", "platform_machine": "arm64"},
    {"os_name": "nt", "sys_platform": "win32", "platform_system": "Windows", "platform_machine": "AMD64"},
)


def _applies(marker: str | None, extra: str) -> bool:
    """Whether a uv.lock marker holds for the project extra being followed, on some platform.
    uv writes the project's conflicting extras as ``extra == 'extra-<n>-<project>-<extra>'``;
    the marker is evaluated with that one extra set, so combinations of two never hold."""
    if not marker:
        return True
    parsed = Marker(marker)
    return any(parsed.evaluate({**_PYTHON, **platform, "extra": extra}) for platform in _PLATFORMS)


@dataclass
class _Graph:
    """uv.lock as dependency lists per node, versions by name, and the project's own marker
    name of each of its extras."""

    deps: dict[_Node, list[dict]] = field(default_factory=dict)
    versions: dict[str, list[str]] = field(default_factory=dict)

    def add(self, package: dict) -> None:
        name, version = normalise(package["name"]), package["version"]
        self.versions.setdefault(name, []).append(version)
        self.deps[(name, version, None)] = package.get("dependencies", [])
        for extra, deps in package.get("optional-dependencies", {}).items():
            self.deps[(name, version, extra)] = deps

    def targets(self, deps: list[dict], extra: str) -> Iterator[_Node]:
        """The nodes a dependency list reaches when the project extra ``extra`` is followed."""
        for dep in deps:
            if not _applies(dep.get("marker"), extra):
                continue
            name = normalise(dep["name"])
            versions = [dep["version"]] if "version" in dep else self.versions.get(name, [])
            for version in versions:
                yield name, version, None
                for wanted in dep.get("extra", []):
                    yield name, version, wanted

    def reach(self, deps: list[dict], extra: str) -> set[str]:
        seen: set[_Node] = set()
        todo = list(self.targets(deps, extra))
        while todo:
            node = todo.pop()
            if node not in seen:
                seen.add(node)
                todo.extend(self.targets(self.deps.get(node, []), extra))
        return {name for name, _, _ in seen}


def load_lock(root: Path) -> Locked:
    lock = tomllib.loads((root / "uv.lock").read_text())
    project = next(p for p in lock["package"] if p.get("source", {}).get("editable") == ".")
    locked = Locked(project=normalise(project["name"]))
    graph = _Graph()
    for package in lock["package"]:
        if normalise(package["name"]) != locked.project:
            graph.add(package)
    locked.versions = {name: list(dict.fromkeys(versions)) for name, versions in graph.versions.items()}
    roots = {"base": ("", project.get("dependencies", []))}
    for extra, deps in project.get("optional-dependencies", {}).items():
        roots[extra] = (f"extra-{len(locked.project)}-{locked.project}-{extra}", deps)
    for label, (marker_extra, deps) in roots.items():
        for name in graph.reach(deps, marker_extra) - {locked.project}:
            locked.extras.setdefault(name, set()).add(label)
    return locked


# --------------------------------------------------------------------------------------------
# The licence check
# --------------------------------------------------------------------------------------------


def _coverage_findings(policy: Policy, locked: Locked) -> list[str]:
    locked_names, recorded = set(locked.versions), set(policy.packages)
    found = [
        f"{n}: no licence recorded in {POLICY} (read it in the package's metadata and add it)"
        for n in sorted(locked_names - recorded)
    ]
    found += [f"{n}: recorded in {POLICY} but not in uv.lock" for n in sorted(recorded - locked_names)]
    for exception in policy.exceptions:
        stale = [n for n in exception.packages if normalise(n) not in locked_names]
        found += [f"{n}: named by an exception but not in uv.lock" for n in stale]
    return found


def _licence_finding(name: str, expression: str, policy: Policy) -> str | None:
    try:
        tree = parse(expression)
    except ExpressionError as error:
        return f"{name}: {error}"
    if allowed(tree, policy.allowed_ids):
        return None
    exception = policy.exception_for(name)
    if exception is None:
        return f"{name}: {expression} is not on the allowlist and no exception names the package"
    if exception.licence != expression:
        return f"{name}: recorded {expression}, but its exception allows {exception.licence}: review it again"
    return None


def _declared(dist: importlib.metadata.Distribution) -> str | None:
    return dist.metadata.get("License-Expression")


def _declared_part(declared: str, recorded: str) -> bool:
    """Whether the recorded expression is the declared one, or the declared one AND more
    (licences of bundled native code the metadata leaves out). Compared as parsed trees."""
    try:
        want, have = parse(declared), parse(recorded)
    except ExpressionError:
        return declared == recorded
    return have == want or (have[0] == "and" and have[1][0] == want)


def metadata_findings(policy: Policy, locked: Locked, dists: Iterable[importlib.metadata.Distribution]) -> list[str]:
    """Installed distributions at a locked version whose declared SPDX expression differs."""
    found = []
    for dist in dists:
        name = normalise(dist.metadata["Name"])
        declared = _declared(dist)
        recorded = policy.packages.get(name)
        if not declared or recorded is None or dist.version not in locked.versions.get(name, []):
            continue
        if not _declared_part(declared, recorded):
            found.append(f"{name} {dist.version}: its metadata declares {declared}, {POLICY} records {recorded}")
    return found


def check(root: Path, dists: Iterable[importlib.metadata.Distribution] | None = None) -> list[str]:
    policy, locked = load_policy(root), load_lock(root)
    found = [f"{name}: recorded twice in {POLICY}" for name in policy.duplicates]
    found += _coverage_findings(policy, locked)
    for name in sorted(set(locked.versions) & set(policy.packages)):
        problem = _licence_finding(name, policy.packages[name], policy)
        if problem:
            found.append(problem)
    found += metadata_findings(policy, locked, importlib.metadata.distributions() if dists is None else dists)
    return found


# --------------------------------------------------------------------------------------------
# THIRD-PARTY-NOTICES.md
# --------------------------------------------------------------------------------------------

_HEADER = """\
# Third-party notices

<!-- Generated by `make third-party-notices` (scripts/third_party.py) from uv.lock and
     scripts/licences.toml. Do not edit by hand: `make lint` fails when it is not current. -->

Specivo Speech is licensed under the Apache License 2.0 (see `LICENSE` and `NOTICE`). The
repository contains no third-party code. This file lists the third-party software that installing
it or building its container images brings in, with each component's licence.

- **Python packages** are installed from `uv.lock`. Which ones depends on the extras: the `api`
  image installs `server`, `media`, `s3` and `otel`; the `cpu` image `server`, `s3`, `otel` and
  `daemon-cpu` (or `gigaam`); the `cuda` image `daemon`, `s3` and `otel`. Packages reached only from
  `dev` are development tools and ship in no image.
- **Licence texts.** Each package's own licence and notice files are installed with it, in
  `site-packages/<name>-<version>.dist-info/` of the environment or image; the images keep them.
- **Model weights** are not part of the software and ship nowhere: see `MODELS.md`.

This list is an engineering record, not legal advice. Licences are SPDX expressions; the check
behind it (`make licence-check`) and its allowlist are described in
`docs/development/licences.md`.
"""


def _escape(text: str) -> str:
    return text.replace("|", "\\|")


def _packages_table(policy: Policy, locked: Locked) -> list[str]:
    lines = [
        "## Python packages",
        "",
        f"{len(locked.versions)} packages. *Extras* names the extras of `pyproject.toml` that install a package on",
        "some platform (`base`: every install).",
        "",
        "| Package | Version | Licence | Extras |",
        "|---|---|---|---|",
    ]
    for name in sorted(locked.versions):
        extras = ", ".join(sorted(locked.extras.get(name, {"(platform-specific)"})))
        versions = ", ".join(locked.versions[name])
        lines.append(f"| {name} | {versions} | {_escape(policy.packages.get(name, '(not recorded)'))} | {extras} |")
    return lines


def _exceptions_section(policy: Policy) -> list[str]:
    lines = ["", "## Licences outside the allowlist", ""]
    for exception in policy.exceptions:
        lines.append(f"- **{', '.join(exception.packages)}** ({exception.licence}): {exception.reason}")
    return lines


def _bundled_section(policy: Policy) -> list[str]:
    lines = ["", "## Native libraries inside the wheels", ""]
    lines += [f"- **{name}**: {text}" for name, text in sorted(policy.bundled.items())]
    return lines


def _system_section(policy: Policy) -> list[str]:
    lines = ["", "## Components of the container images outside Python", ""]
    for item in policy.system:
        note = " ".join(item["note"].split())
        lines.append(f"- **{item['name']}** ({item['licence']}): {note} Source: {item['source']}")
    return lines


def render(root: Path) -> str:
    policy, locked = load_policy(root), load_lock(root)
    lines = [_HEADER.rstrip("\n"), ""]
    lines += _system_section(policy)[1:]
    lines += _bundled_section(policy)
    lines += _exceptions_section(policy)
    lines += [""] + _packages_table(policy, locked)
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------


def _run_check(root: Path) -> int:
    found = check(root)
    for line in found:
        print(line)
    if found:
        print(f"{len(found)} licence finding(s); see docs/development/licences.md", file=sys.stderr)
        return 1
    print(f"licences: {len(load_lock(root).versions)} locked packages, all allowed or named exceptions")
    return 0


def _run_notices(root: Path, check_only: bool) -> int:
    text = render(root)
    path = root / NOTICES
    if not check_only:
        path.write_text(text)
        print(f"{NOTICES} written")
        return 0
    if path.exists() and path.read_text() == text:
        print(f"{NOTICES} is current")
        return 0
    print(f"{NOTICES} is not current: run `make third-party-notices`", file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="the licence check of uv.lock")
    notices = sub.add_parser("notices", help=f"write {NOTICES}")
    notices.add_argument("--check", action="store_true", help="exit 1 when the file is not current")
    args = parser.parse_args(argv)
    if args.command == "check":
        return _run_check(args.root)
    return _run_notices(args.root, args.check)


if __name__ == "__main__":
    sys.exit(main())

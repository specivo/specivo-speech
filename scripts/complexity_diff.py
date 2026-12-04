"""Structure check for the current change: only what it added or made worse.

``make complexity`` reports the whole package, so a new problem drowns in old
debt. This script compares the Python files under ``src/specivo_speech/`` and
``scripts/`` that changed since the merge base with ``BASE`` (committed, staged, unstaged and
untracked work alike) against their version on the base, and lists:

  * functions above the cognitive complexity limit (complexipy's default, 15)
    that are new or got more complex; nested functions and classes count in
    the function that holds them, as complexipy scores them;
  * added markers that hide complexity: ``# noqa`` for C901, PLR09xx or
    complexipy, and ``# complexipy: ignore``;
  * modules over the line limit that grew.

It is a prompt for judgement, not a gate: it exits 0 whatever it finds (2 if
git fails, for example on an unknown base). Run it once the
code and its tests are written, before the first test run, and fix what will
keep growing (see the "Structure check" step of the feature workflow).

Usage: ``uv run python scripts/complexity_diff.py [--base release/x.y.z]``
(``make complexity-diff`` passes ``BASE``).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass

from complexipy import code_complexity

# The trees whose Python files are checked: the package and the developer scripts.
CHECKED_DIRS = ("src/specivo_speech", "scripts")
DEFAULT_MAX_COMPLEXITY = 15
DEFAULT_MAX_LINES = 800
# Markers that hide complexity: ruff's (C901, PLR09xx) and complexipy's own.
_NOQA_COMPLEXITY = re.compile(r"#\s*(noqa\b[^#]*\b(C901|PLR09\d\d|complexipy)\b|complexipy:\s*ignore)")


@dataclass(frozen=True)
class Finding:
    path: str
    message: str
    line: int | None = None

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{where}: {self.message}"


def _git(*args: str) -> str:
    # A developer tool: git from PATH, with arguments built by this script.
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def default_base() -> str:
    """The newest local release branch, as the Makefile's ``BASE``."""
    out = _git("for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/heads/release/*")
    return out.split("\n", 1)[0].strip()


@dataclass(frozen=True)
class Changes:
    """The change since the merge base.

    ``files`` maps each changed file to its path on the base (the old name of a
    renamed file, None for a new one). ``touched`` maps each base path the
    change modified, renamed or deleted to its path now (None if deleted):
    code that moved out of those files into another one is not new.
    """

    files: dict[str, str | None]
    touched: dict[str, str | None]


def parse_name_status(name_status: str, untracked: Iterable[str] = ()) -> Changes:
    """Read ``git diff --name-status -M -z`` output (plus untracked paths)."""
    files: dict[str, str | None] = dict.fromkeys(untracked)
    touched: dict[str, str | None] = {}
    tokens = iter(name_status.split("\0"))
    for status in tokens:
        if not status:
            continue
        path = next(tokens)
        if status.startswith("R"):
            new = next(tokens)
            files[new] = path
            touched[path] = new
        elif status.startswith("C"):
            files[next(tokens)] = None  # a copy is new code; its source did not change
        elif status == "A":
            files[path] = None
        elif status == "D":
            touched[path] = None
        else:
            files[path] = path
            touched[path] = path
    return Changes(files, touched)


def changes_since(merge_base: str) -> Changes:
    """Python files under ``CHECKED_DIRS`` changed since ``merge_base``, untracked included."""
    pathspecs = [f"{directory}/*.py" for directory in CHECKED_DIRS]
    name_status = _git("diff", "--name-status", "-M", "-z", merge_base, "--", *pathspecs)
    untracked = _git("ls-files", "--others", "--exclude-standard", "-z", "--", *pathspecs)
    return parse_name_status(name_status, filter(None, untracked.split("\0")))


def base_source(merge_base: str, path: str | None) -> str | None:
    """The file as it was on the merge base, or None for a new file."""
    if path is None:
        return None
    try:
        return _git("show", f"{merge_base}:{path}")
    except subprocess.CalledProcessError:
        return None


def head_source(path: str | None) -> str | None:
    """The file as it is in the working tree, or None if it is gone."""
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


@dataclass(frozen=True)
class Baseline:
    """Code the change took out of the files it touched.

    A function or line that left one touched file and shows up in another one
    moved; it is not new. A name that is still in its own file did not move,
    so a new function that only shares its name is still reported.
    """

    complexities: dict[str, int]
    lines: frozenset[str]

    @classmethod
    def of(cls, touched: Iterable[tuple[str, str | None]]) -> Baseline:
        """Build it from (base source, current source or None) pairs."""
        complexities: dict[str, int] = {}
        lines: set[str] = set()
        for base, head in touched:
            kept = _complexities(head) if head is not None else {}
            for name, (score, _line) in _complexities(base).items():
                if name not in kept:
                    complexities[name] = max(score, complexities.get(name, 0))
            kept_lines = {line.strip() for line in (head or "").splitlines()}
            lines.update(line.strip() for line in base.splitlines() if line.strip() not in kept_lines)
        return cls(complexities, frozenset(lines))


EMPTY_BASELINE = Baseline({}, frozenset())


def _complexities(source: str) -> dict[str, tuple[int, int]]:
    """Function name -> (cognitive complexity, line). Duplicate names keep the worst.

    Names are dotted: ``Class.method``. complexipy scores top-level functions and
    methods; a nested function or class adds to the function that holds it. A file
    that does not parse yields nothing: ruff reports the syntax error.
    """
    found: dict[str, tuple[int, int]] = {}
    try:
        # no_ignore: a complexipy ignore marker must not hide a function from this check.
        functions = code_complexity(source, no_ignore=True, with_plans=False).functions
    except ValueError:
        return found
    for function in functions:
        name = function.name.replace("::", ".")
        if name not in found or function.complexity > found[name][0]:
            found[name] = (function.complexity, function.line_start)
    return found


def function_findings(
    path: str,
    base: str | None,
    head: str,
    max_complexity: int = DEFAULT_MAX_COMPLEXITY,
    baseline: Baseline = EMPTY_BASELINE,
) -> list[Finding]:
    """Functions above ``max_complexity`` that are new or got more complex."""
    before = {name: score for name, (score, _line) in _complexities(base).items()} if base else {}
    findings = []
    for name, (score, line) in sorted(_complexities(head).items(), key=lambda kv: kv[1][1]):
        if score <= max_complexity:
            continue
        old = before.get(name, baseline.complexities.get(name))
        if old is None:
            change = "new"
        elif score > old:
            change = f"was {old}"
        else:
            continue
        findings.append(Finding(path, f"{name} - cognitive {score}, {change}", line))
    return findings


def noqa_findings(path: str, base: str | None, head: str, baseline: Baseline = EMPTY_BASELINE) -> list[Finding]:
    """Complexity ``noqa`` markers on lines the change added (moved lines are not added)."""
    old_lines = baseline.lines | {line.strip() for line in (base or "").splitlines()}
    return [
        Finding(path, match.group(0).strip(), number)
        for number, line in enumerate(head.splitlines(), 1)
        if (match := _NOQA_COMPLEXITY.search(line)) and line.strip() not in old_lines
    ]


def size_finding(path: str, base: str | None, head: str, max_lines: int = DEFAULT_MAX_LINES) -> Finding | None:
    """A module over ``max_lines`` lines that the change made longer."""
    lines = len(head.splitlines())
    old = len(base.splitlines()) if base is not None else 0
    if lines <= max_lines or lines <= old:
        return None
    return Finding(path, f"{lines} lines (+{lines - old}), limit {max_lines}")


def _section(title: str, findings: Iterable[Finding]) -> int:
    items = list(findings)
    print(f"## {title}: {len(items) or 'none'}")
    for item in items:
        print(f"  {item}")
    return len(items)


def collect(
    bases: dict[str, str | None], baseline: Baseline, max_complexity: int, max_lines: int
) -> tuple[list[Finding], list[Finding], list[Finding]]:
    """Check each changed file against its base: functions, noqa, sizes."""
    functions: list[Finding] = []
    noqa: list[Finding] = []
    sizes: list[Finding] = []
    for path, base in sorted(bases.items()):
        head = head_source(path)
        if head is None:
            continue
        functions += function_findings(path, base, head, max_complexity, baseline)
        noqa += noqa_findings(path, base, head, baseline)
        if finding := size_finding(path, base, head, max_lines):
            sizes.append(finding)
    return functions, noqa, sizes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--base", default="", help="base branch (default: newest release/*)")
    parser.add_argument(
        "--max-complexity",
        type=int,
        default=DEFAULT_MAX_COMPLEXITY,
        help="highest cognitive complexity left unlisted (complexipy's default)",
    )
    parser.add_argument("--max-lines", type=int, default=DEFAULT_MAX_LINES)
    args = parser.parse_args(argv)

    try:
        os.chdir(_git("rev-parse", "--show-toplevel").strip())
        base_ref = args.base or default_base()
        if not base_ref:
            print("No base branch: pass --base (or BASE=...).", file=sys.stderr)
            return 2
        merge_base = _git("merge-base", base_ref, "HEAD").strip()
        changes = changes_since(merge_base)
        baseline = Baseline.of(
            (base, head_source(head_path))
            for base_path, head_path in changes.touched.items()
            if (base := base_source(merge_base, base_path)) is not None
        )
        bases = {path: base_source(merge_base, base_path) for path, base_path in changes.files.items()}
    except subprocess.CalledProcessError as exc:
        print(f"git {' '.join(exc.cmd[1:])} failed: {exc.stderr.strip()}", file=sys.stderr)
        return 2
    print(f"Structure check against {base_ref} ({merge_base[:10]}): {len(changes.files)} changed module(s)\n")

    functions, noqa, sizes = collect(bases, baseline, args.max_complexity, args.max_lines)

    total = _section(
        f"Functions above cognitive complexity {args.max_complexity} that are new or more complex", functions
    )
    total += _section("New complexity noqa (not allowed in new code)", noqa)
    total += _section(f"Modules over {args.max_lines} lines that grew", sizes)
    print(
        f"\n{total} item(s) to judge. Fix what will keep growing; leave flat, linear code and untouched old debt."
        if total
        else "\nNothing to fix."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

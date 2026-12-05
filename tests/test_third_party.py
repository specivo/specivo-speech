"""The licence check and THIRD-PARTY-NOTICES.md (``scripts/third_party.py``)."""

from __future__ import annotations

import importlib.util
import sys
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = ROOT / "scripts" / "third_party.py"
_spec = importlib.util.spec_from_file_location("third_party", _SCRIPT)
assert _spec is not None and _spec.loader is not None
tp = importlib.util.module_from_spec(_spec)
sys.modules["third_party"] = tp  # dataclasses resolve annotations through sys.modules
_spec.loader.exec_module(tp)

ALLOWED = frozenset({"MIT", "Apache-2.0", "BSD-3-Clause"})


# --------------------------------------------------------------------------------------------
# SPDX expressions
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expression", "ok"),
    [
        ("MIT", True),
        ("MIT AND Apache-2.0", True),
        ("MIT AND GPL-2.0-or-later", False),
        ("GPL-2.0-or-later OR MIT", True),
        ("(GPL-2.0-only OR MIT) AND BSD-3-Clause", True),
        ("(GPL-2.0-only OR LGPL-3.0-only) AND MIT", False),
        ("GPL-3.0-or-later WITH GCC-exception-3.1", False),
        ("LicenseRef-Unknown", False),
    ],
)
def test_an_expression_is_allowed_when_every_and_and_one_or_side_is(expression: str, ok: bool) -> None:
    assert tp.allowed(tp.parse(expression), ALLOWED) is ok


def test_with_binds_to_its_licence() -> None:
    assert tp.parse("GPL-3.0-or-later WITH GCC-exception-3.1 AND MIT") == (
        "and",
        [("id", "GPL-3.0-or-later WITH GCC-exception-3.1"), ("id", "MIT")],
    )


@pytest.mark.parametrize("expression", ["", "MIT AND", "(MIT", "MIT)", "MIT OR OR BSD", "MIT, BSD", "AND MIT"])
def test_an_unreadable_expression_is_refused(expression: str) -> None:
    with pytest.raises(tp.ExpressionError):
        tp.parse(expression)


# --------------------------------------------------------------------------------------------
# The check, on a small repository
# --------------------------------------------------------------------------------------------

LOCK = """\
version = 1

[[package]]
name = "demo"
version = "1.0.0"
source = { editable = "." }
dependencies = [{ name = "alpha" }]

[package.optional-dependencies]
db = [{ name = "driver" }]
gpu = [{ name = "engine", version = "2.0+gpu", source = { registry = "https://example.org/gpu" } }]
cpu = [{ name = "engine", version = "2.0+cpu", source = { registry = "https://example.org/cpu" } }]
dev = [{ name = "tester", extra = ["fast"] }]

[[package]]
name = "alpha"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "winonly", marker = "sys_platform == 'win32'" }]

[[package]]
name = "driver"
version = "3.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "engine"
version = "2.0+cpu"
source = { registry = "https://example.org/cpu" }

[[package]]
name = "engine"
version = "2.0+gpu"
source = { registry = "https://example.org/gpu" }
dependencies = [
    { name = "vendor-runtime", marker = "sys_platform == 'linux'" },
    { name = "never", marker = "extra == 'extra-4-demo-cpu' and extra == 'extra-4-demo-gpu'" },
]

[[package]]
name = "vendor-runtime"
version = "12.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "never"
version = "1.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "winonly"
version = "1.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "tester"
version = "5.0"
source = { registry = "https://pypi.org/simple" }

[package.optional-dependencies]
fast = [{ name = "speedup" }]

[[package]]
name = "speedup"
version = "0.1"
source = { registry = "https://pypi.org/simple" }
"""

POLICY = """\
[allow]
MIT = ["MIT"]
BSD = ["BSD-3-Clause"]

[[exception]]
packages = ["driver"]
licence = "LGPL-3.0-only"
reason = "Used unmodified."

[[exception]]
packages = ["vendor-runtime"]
licence = "LicenseRef-Vendor"
reason = "A platform runtime."

[bundled]
engine = "A native library."

[[system]]
name = "A tool"
licence = "GPL-2.0-or-later"
note = "Run as a separate program."
source = "https://example.org/src"

[packages]
alpha = "MIT"
driver = "LGPL-3.0-only"
engine = "BSD-3-Clause"
vendor-runtime = "LicenseRef-Vendor"
never = "MIT"
winonly = "BSD-3-Clause"
tester = "MIT"
speedup = "MIT OR GPL-2.0-only"
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "uv.lock").write_text(LOCK)
    (tmp_path / "scripts" / "licences.toml").write_text(POLICY)
    return tmp_path


def _policy(repo: Path, old: str, new: str) -> None:
    path = repo / "scripts" / "licences.toml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def _dist(name: str, version: str, expression: str | None) -> object:
    metadata = Message()
    metadata["Name"] = name
    if expression:
        metadata["License-Expression"] = expression

    return SimpleNamespace(metadata=metadata, version=version)


def test_a_recorded_and_allowed_lock_passes(repo: Path) -> None:
    assert tp.check(repo, dists=[]) == []


def test_a_locked_package_without_a_licence_fails(repo: Path) -> None:
    _policy(repo, 'alpha = "MIT"\n', "")
    expected = f"alpha: no licence recorded in {tp.POLICY} (read it in the package's metadata and add it)"
    assert tp.check(repo, dists=[]) == [expected]


def test_a_recorded_package_that_is_not_locked_fails(repo: Path) -> None:
    _policy(repo, 'alpha = "MIT"\n', 'alpha = "MIT"\ngone = "MIT"\n')
    assert tp.check(repo, dists=[]) == [f"gone: recorded in {tp.POLICY} but not in uv.lock"]


def test_a_licence_outside_the_allowlist_needs_an_exception(repo: Path) -> None:
    _policy(repo, 'alpha = "MIT"', 'alpha = "GPL-3.0-only"')
    expected = "alpha: GPL-3.0-only is not on the allowlist and no exception names the package"
    assert tp.check(repo, dists=[]) == [expected]


def test_an_exception_applies_only_to_the_expression_it_names(repo: Path) -> None:
    _policy(repo, 'driver = "LGPL-3.0-only"', 'driver = "GPL-3.0-only"')
    expected = "driver: recorded GPL-3.0-only, but its exception allows LGPL-3.0-only: review it again"
    assert tp.check(repo, dists=[]) == [expected]


def test_an_exception_for_a_package_that_is_not_locked_fails(repo: Path) -> None:
    _policy(repo, 'packages = ["driver"]', 'packages = ["driver", "removed"]')
    assert tp.check(repo, dists=[]) == ["removed: named by an exception but not in uv.lock"]


def test_an_unreadable_expression_fails_the_check(repo: Path) -> None:
    _policy(repo, 'alpha = "MIT"', 'alpha = "MIT AND"')
    assert tp.check(repo, dists=[]) == ["alpha: unexpected end"]


def test_installed_metadata_that_declares_another_licence_fails(repo: Path) -> None:
    dists = [
        _dist("Alpha", "1.0", "Apache-2.0"),  # changed: reported
        _dist("engine", "2.0+cpu", "BSD-3-Clause"),  # the same
        _dist("driver", "3.0", "LGPL-3.0-only"),
        _dist("tester", "4.0", "Apache-2.0"),  # not the locked version: skipped
        _dist("winonly", "1.0", None),  # declares nothing: skipped
    ]
    assert tp.check(repo, dists=dists) == [f"alpha 1.0: its metadata declares Apache-2.0, {tp.POLICY} records MIT"]


def test_a_recorded_expression_may_add_bundled_licences_to_the_declared_one(repo: Path) -> None:
    _policy(repo, 'alpha = "MIT"', 'alpha = "MIT AND BSD-3-Clause"')
    assert tp.check(repo, dists=[_dist("alpha", "1.0", "MIT")]) == []


# --------------------------------------------------------------------------------------------
# Extras and THIRD-PARTY-NOTICES.md
# --------------------------------------------------------------------------------------------


def test_extras_follow_requested_extras_versions_and_markers(repo: Path) -> None:
    extras = tp.load_lock(repo).extras
    assert extras["alpha"] == {"base"}
    assert extras["winonly"] == {"base"}, "a platform marker counts when it holds on some platform"
    assert extras["driver"] == {"db"}
    assert extras["engine"] == {"cpu", "gpu"}
    assert extras["vendor-runtime"] == {"gpu"}, "only the version the gpu extra pins brings it"
    assert "never" not in extras, "two conflicting extras of the project never hold together"
    assert extras["speedup"] == {"dev"}, "a requested extra of a dependency is followed"


def test_the_notices_list_every_package_and_the_policy_texts(repo: Path) -> None:
    text = tp.render(repo)
    assert "| engine | 2.0+cpu, 2.0+gpu | BSD-3-Clause | cpu, gpu |" in text
    assert "| speedup | 0.1 | MIT OR GPL-2.0-only | dev |" in text
    assert "| never | 1.0 | MIT | (platform-specific) |" in text
    assert "- **driver** (LGPL-3.0-only): Used unmodified." in text
    assert "- **engine**: A native library." in text
    assert "- **A tool** (GPL-2.0-or-later): Run as a separate program. Source: https://example.org/src" in text


def test_notices_check_fails_until_the_file_is_written(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert tp.main(["--root", str(repo), "notices", "--check"]) == 1
    assert tp.main(["--root", str(repo), "notices"]) == 0
    assert tp.main(["--root", str(repo), "notices", "--check"]) == 0
    _policy(repo, 'alpha = "MIT"', 'alpha = "BSD-3-Clause"')
    assert tp.main(["--root", str(repo), "notices", "--check"]) == 1
    assert "make third-party-notices" in capsys.readouterr().err


def test_the_repository_passes_and_its_notices_are_current() -> None:
    assert tp.check(ROOT) == []
    assert (ROOT / tp.NOTICES).read_text() == tp.render(ROOT)


def test_a_package_recorded_twice_fails(repo: Path) -> None:
    _policy(repo, 'alpha = "MIT"\n', 'alpha = "MIT"\nAlpha = "MIT"\n')
    assert tp.check(repo, dists=[]) == [f"alpha: recorded twice in {tp.POLICY}"]


def test_an_exception_matches_a_package_name_however_it_is_spelled(repo: Path) -> None:
    _policy(repo, 'packages = ["driver"]', 'packages = ["Driver"]')
    assert tp.check(repo, dists=[]) == []


@pytest.mark.parametrize(
    ("declared", "recorded", "ok"),
    [
        ("MIT", "MIT", True),
        ("MIT", "MIT AND BSD-3-Clause", True),
        ("MIT OR Apache-2.0", "(MIT OR Apache-2.0) AND BSD-3-Clause", True),
        ("MIT OR Apache-2.0", "MIT OR Apache-2.0 AND BSD-3-Clause", False),  # reads MIT OR (Apache AND BSD)
        ("MIT", "BSD-3-Clause AND MIT", False),
        ("Apache-2.0", "MIT", False),
    ],
)
def test_the_recorded_licence_may_only_add_to_the_declared_one(declared: str, recorded: str, ok: bool) -> None:
    assert tp._declared_part(declared, recorded) is ok

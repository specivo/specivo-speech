"""``scripts/check_supply_chain.py``: what it says about the pytest ``make sandbox-test`` installs."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
LOCK = {"package": [{"name": "pytest", "version": "9.2.0", "wheels": [{"hash": "sha256:aa"}, {"hash": "sha256:bb"}]}]}


@pytest.fixture(scope="module")
def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_supply_chain", ROOT / "scripts" / "check_supply_chain.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("line", "found"),
    [
        ("pytest==9.2.0 --hash=sha256:bb", 0),
        ("pytest==9.1.0 --hash=sha256:bb", 1),
        ("pytest==9.2.0 --hash=sha256:cc", 1),
        ("pytest==9.2.0", 1),
        ("other==1.0 --hash=sha256:aa", 1),
    ],
)
def test_a_pin_is_the_locks_version_and_hash(script: ModuleType, tmp_path: Path, line: str, found: int) -> None:
    path = tmp_path / "requirements.txt"
    path.write_text(f"# a comment\n\n{line}\n")
    assert len(script.requirements_findings(path, LOCK)) == found


def test_the_repository_passes(script: ModuleType) -> None:
    assert script.findings(ROOT) == []

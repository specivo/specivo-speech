"""The DCO sign-off check of pull requests (``scripts/check_dco.sh``), on small repositories."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

# --------------------------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, name: str, message: str) -> None:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "dev@example.com")
    _git(tmp_path, "config", "user.name", "Dev")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    _commit(tmp_path, "base.txt", "chore: base")
    return tmp_path


def _dco(repo: Path) -> subprocess.CompletedProcess[str]:
    script = ROOT / "scripts" / "check_dco.sh"
    return subprocess.run([str(script), "main", "HEAD"], cwd=repo, capture_output=True, text=True)


def test_signed_off_commits_pass(git_repo: Path) -> None:
    _git(git_repo, "checkout", "-q", "-b", "work")
    _commit(git_repo, "a.txt", "feat: a\n\nSigned-off-by: Dev <dev@example.com>")
    result = _dco(git_repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "all 1 commit(s) signed off" in result.stdout


def test_a_commit_without_a_sign_off_fails(git_repo: Path) -> None:
    _git(git_repo, "checkout", "-q", "-b", "work")
    _commit(git_repo, "a.txt", "feat: a\n\nSigned-off-by: Dev <dev@example.com>")
    _commit(git_repo, "b.txt", "feat: b")
    _commit(git_repo, "c.txt", "feat: c\n\nThe text mentions Signed-off-by: in passing.")
    result = _dco(git_repo)
    assert result.returncode == 1
    assert "not signed off" in result.stdout and "feat: b" in result.stdout and "feat: c" in result.stdout
    assert "2 of 3 commit(s)" in result.stderr


def test_merge_commits_and_commits_merged_in_from_the_target_need_no_sign_off(git_repo: Path) -> None:
    _git(git_repo, "checkout", "-q", "-b", "work")
    _commit(git_repo, "a.txt", "feat: a\n\nSigned-off-by: Dev <dev@example.com>")
    _git(git_repo, "checkout", "-q", "main")
    _commit(git_repo, "m.txt", "chore: on main")
    _git(git_repo, "checkout", "-q", "work")
    _git(git_repo, "merge", "-q", "--no-ff", "main", "-m", "Merge branch 'main' into work")
    result = _dco(git_repo)
    assert result.returncode == 0, result.stdout + result.stderr


def test_an_unknown_ref_is_an_error_not_a_pass(git_repo: Path) -> None:
    script = ROOT / "scripts" / "check_dco.sh"
    result = subprocess.run([str(script), "no-such-branch", "HEAD"], cwd=git_repo, capture_output=True, text=True)
    assert result.returncode == 2
    assert "unknown commit or ref: no-such-branch" in result.stderr

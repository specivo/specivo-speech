"""core.operator_only: directories that nobody but the operator may change."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from specivo_speech.core import operator_only
from specivo_speech.core.settings import ConfigurationError

pytestmark = pytest.mark.skipif(not hasattr(os, "getuid"), reason="owners and modes are POSIX")

needs_permissions = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores directory permissions"
)


def _uid() -> int:
    return os.getuid()


def _owned_by(owners: dict[Path, int]) -> operator_only.Lstat:
    """An lstat that reports another owner for the paths given; the real call otherwise."""

    def lstat(path: Path) -> os.stat_result:
        st = os.lstat(path)
        if path not in owners:
            return st
        fields = list(st[:10])
        fields[stat.ST_UID] = owners[path]
        return os.stat_result(fields)

    return lstat


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A clean directory: a file, a subdirectory with a file, created with mode 0755/0644."""
    root = tmp_path / "overlay"
    (root / "sub").mkdir(parents=True)
    (root / "a.yaml").write_text("models: []\n")
    (root / "sub" / "b.bin").write_bytes(b"x")
    for path in (root, root / "sub"):
        path.chmod(0o755)
    for path in (root / "a.yaml", root / "sub" / "b.bin"):
        path.chmod(0o644)
    return root


def test_an_owned_clean_directory_passes(tree: Path) -> None:
    assert operator_only.problems(tree, _uid()) == []
    operator_only.check(tree, "MODELS_OVERLAY_DIR")


@pytest.mark.parametrize(
    ("relative", "mode", "who"),
    [
        (".", 0o775, "its group"),
        ("sub", 0o757, "others"),
        ("a.yaml", 0o664, "its group"),
        ("sub/b.bin", 0o646, "others"),
        ("a.yaml", 0o666, "its group and others"),
    ],
)
def test_group_or_other_write_is_refused(tree: Path, relative: str, mode: int, who: str) -> None:
    path = (tree / relative).resolve()
    path.chmod(mode)
    with pytest.raises(operator_only.NotOperatorOnly) as caught:
        operator_only.check(tree, "MODELS_OVERLAY_DIR")
    text = str(caught.value)
    assert f"{path} can be written by {who}" in text
    assert text.startswith(f"MODELS_OVERLAY_DIR {tree} ")
    assert "chmod -R go-w" in text and f"chown -R {_uid()}:{_uid()}" in text


def test_a_file_of_another_account_is_refused(tree: Path) -> None:
    lstat = _owned_by({tree.resolve() / "sub" / "b.bin": 4242})
    with pytest.raises(operator_only.NotOperatorOnly, match=r"b\.bin belongs to uid 4242"):
        operator_only.check(tree, "MODELS_DIR", lstat=lstat)


def test_everything_is_foreign_to_another_service_account(tree: Path) -> None:
    other = _uid() + 4242
    found = operator_only.problems(tree, other)
    assert f"{tree.resolve()} belongs to uid {_uid()}" in found
    assert any(p.endswith(f"b.bin belongs to uid {_uid()}") for p in found)


def test_root_owned_files_pass(tree: Path) -> None:
    lstat = _owned_by({tree.resolve(): 0, tree.resolve() / "a.yaml": 0})
    operator_only.check(tree, "MODELS_OVERLAY_DIR", lstat=lstat)


def test_the_error_type_is_the_callers(tree: Path) -> None:
    class Mine(ConfigurationError):
        pass

    (tree / "a.yaml").chmod(0o664)
    with pytest.raises(Mine):
        operator_only.check(tree, "X", Mine)


def test_a_link_inside_the_directory_passes(tree: Path) -> None:
    """The Hugging Face cache links snapshots to blobs within the directory."""
    (tree / "link.bin").symlink_to("sub/b.bin")
    (tree / "sub-link").symlink_to("sub", target_is_directory=True)
    assert operator_only.problems(tree, _uid()) == []


def test_a_link_out_of_the_directory_is_refused(tree: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere.yaml"
    outside.write_text("models: []\n")
    (tree / "c.yaml").symlink_to(outside)
    with pytest.raises(operator_only.NotOperatorOnly, match="c.yaml is a symbolic link to .*elsewhere.yaml, outside"):
        operator_only.check(tree, "MODELS_OVERLAY_DIR")


def test_a_link_to_a_directory_out_of_it_is_not_walked_but_refused(tree: Path, tmp_path: Path) -> None:
    outside = tmp_path / "open"
    outside.mkdir()
    (outside / "w.yaml").write_text("")
    (outside / "w.yaml").chmod(0o666)
    (tree / "more").symlink_to(outside, target_is_directory=True)
    found = operator_only.problems(tree, _uid())
    assert len(found) == 1 and "more is a symbolic link" in found[0]


def test_the_configured_path_may_be_a_link(tree: Path, tmp_path: Path) -> None:
    link = tmp_path / "configured"
    link.symlink_to(tree, target_is_directory=True)
    operator_only.check(link, "MODELS_OVERLAY_DIR")
    (tree / "a.yaml").chmod(0o664)
    with pytest.raises(operator_only.NotOperatorOnly, match=f"{tree.resolve() / 'a.yaml'} can be written"):
        operator_only.check(link, "MODELS_OVERLAY_DIR")


def test_a_writable_parent_is_refused(tmp_path: Path) -> None:
    parent = tmp_path / "shared"
    root = parent / "overlay"
    root.mkdir(parents=True)
    parent.chmod(0o777)
    try:
        with pytest.raises(operator_only.NotOperatorOnly, match=r"shared \(a parent directory\) can be written"):
            operator_only.check(root, "MODELS_OVERLAY_DIR")
    finally:
        parent.chmod(0o755)


def test_a_sticky_writable_parent_passes(tmp_path: Path) -> None:
    """Like /tmp: others may add entries but not rename or remove this one."""
    parent = tmp_path / "shared"
    root = parent / "overlay"
    root.mkdir(parents=True)
    parent.chmod(0o1777)
    try:
        operator_only.check(root, "MODELS_OVERLAY_DIR")
    finally:
        parent.chmod(0o755)


def test_a_parent_of_another_account_is_refused(tree: Path) -> None:
    parent = tree.resolve().parent
    lstat = _owned_by({parent: 4242})
    with pytest.raises(operator_only.NotOperatorOnly, match=f"{parent} belongs to uid 4242"):
        operator_only.check(tree, "MODELS_DIR", lstat=lstat)


def test_many_problems_are_counted_not_all_listed(tree: Path) -> None:
    for i in range(8):
        (tree / f"f{i}").write_text("")
        (tree / f"f{i}").chmod(0o666)
    with pytest.raises(operator_only.NotOperatorOnly, match="; and 3 more"):
        operator_only.check(tree, "MODELS_DIR")


@needs_permissions
def test_a_directory_it_cannot_list_is_not_walked(tree: Path) -> None:
    (tree / "sub" / "b.bin").chmod(0o666)
    (tree / "sub").chmod(0o000)
    try:
        assert operator_only.problems(tree, _uid()) == []
    finally:
        (tree / "sub").chmod(0o755)


def test_a_file_removed_during_the_walk_is_skipped(tree: Path) -> None:
    gone = tree.resolve() / "a.yaml"

    def lstat(path: Path) -> os.stat_result:
        if path == gone:
            raise FileNotFoundError(path)
        return os.lstat(path)

    assert operator_only.problems(tree, _uid(), lstat) == []


def test_a_link_chain_out_and_back_in_is_refused(tree: Path, tmp_path: Path) -> None:
    """The hop outside could be repointed after the check."""
    hops = tmp_path / "hops"
    hops.mkdir()
    (hops / "hop").symlink_to(tree.resolve() / "a.yaml")
    (tree / "c.yaml").symlink_to(hops / "hop")
    found = operator_only.problems(tree, _uid())
    assert found == [f"{tree.resolve() / 'c.yaml'} is a symbolic link to {hops / 'hop'}, outside {tree.resolve()}"]


def test_check_returns_the_resolved_directory(tree: Path, tmp_path: Path) -> None:
    link = tmp_path / "configured"
    link.symlink_to(tree, target_is_directory=True)
    assert operator_only.check(link, "MODELS_DIR") == tree.resolve()


def test_a_configured_link_in_a_writable_directory_is_refused(tree: Path, tmp_path: Path) -> None:
    """Whoever can write there can swap the link for another directory."""
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "configured").symlink_to(tree, target_is_directory=True)
    shared.chmod(0o777)
    try:
        with pytest.raises(operator_only.NotOperatorOnly, match=r"shared \(a parent directory\) can be written"):
            operator_only.check(shared / "configured", "MODELS_DIR")
    finally:
        shared.chmod(0o755)


def test_a_configured_link_of_another_account_is_refused(tree: Path, tmp_path: Path) -> None:
    link = tmp_path / "configured"
    link.symlink_to(tree, target_is_directory=True)
    with pytest.raises(operator_only.NotOperatorOnly, match="configured belongs to uid 4242"):
        operator_only.check(link, "MODELS_DIR", lstat=_owned_by({link: 4242}))


def test_a_sticky_directory_inside_is_still_refused(tree: Path) -> None:
    """The sticky exception is for the parents only: inside, nobody else may add files."""
    (tree / "sub").chmod(0o1777)
    with pytest.raises(operator_only.NotOperatorOnly, match="sub can be written by its group and others"):
        operator_only.check(tree, "MODELS_DIR")


def test_a_sticky_parent_of_another_account_is_refused(tmp_path: Path) -> None:
    parent = tmp_path / "shared"
    root = parent / "overlay"
    root.mkdir(parents=True)
    parent.chmod(0o1777)
    try:
        with pytest.raises(operator_only.NotOperatorOnly, match="shared belongs to uid 4242"):
            operator_only.check(root, "MODELS_DIR", lstat=_owned_by({parent: 4242}))
    finally:
        parent.chmod(0o755)


@needs_permissions
def test_entries_it_cannot_look_at_are_skipped(tree: Path) -> None:
    """A directory it may list but not enter: what is in it cannot be loaded either."""
    (tree / "sub").chmod(0o644)
    try:
        assert operator_only.problems(tree, _uid()) == []
    finally:
        (tree / "sub").chmod(0o755)


@needs_permissions
def test_a_directory_it_can_enter_but_not_list_is_refused(tree: Path) -> None:
    """Its files can still be opened by name, so they would be loaded unchecked."""
    (tree / "sub" / "b.bin").chmod(0o666)
    (tree / "sub").chmod(0o311)
    try:
        found = operator_only.problems(tree, _uid())
    finally:
        (tree / "sub").chmod(0o755)
    assert found == [f"{tree.resolve() / 'sub'} can be entered but not listed, so what is in it cannot be checked"]


def test_every_hop_of_a_configured_link_chain_is_checked(tree: Path, tmp_path: Path) -> None:
    """configured -> shared/hop -> tree: the middle link lives in a directory on neither the
    configured nor the resolved path, and whoever can write there could repoint it."""
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "hop").symlink_to(tree, target_is_directory=True)
    (tmp_path / "configured").symlink_to(shared / "hop", target_is_directory=True)
    operator_only.check(tmp_path / "configured", "MODELS_DIR")
    shared.chmod(0o777)
    try:
        with pytest.raises(operator_only.NotOperatorOnly, match=r"shared \(a parent directory\) can be written"):
            operator_only.check(tmp_path / "configured", "MODELS_DIR")
    finally:
        shared.chmod(0o755)

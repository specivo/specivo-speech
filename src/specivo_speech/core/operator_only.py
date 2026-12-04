"""Directories that only the operator may change: the models and the catalogue overlay.

The service loads model weights from ``MODELS_DIR`` and catalogue entries from
``MODELS_OVERLAY_DIR``. An entry decides which weights are fetched and loaded, and the
loaders of some weights can run code (pickled checkpoints, see ``.trivyignore``). So the
service trusts these directories only when nobody but the operator can change them, and
refuses to start otherwise. NLTK applies the same rule to its data, and OpenSSH's
``StrictModes`` to a user's keys.

``check`` refuses a directory when the directory, anything in it, or a directory on the
path to it:

- belongs to an account other than the one the service runs as or root;
- can be written by its group or by others. A parent directory with the sticky bit
  (``/tmp``) may be writable by others: they cannot rename or remove what is in it.

Root: a file owned by root (uid 0) passes. Root can change any file on the machine
anyway, so trusting it trusts no one new. ``root:root`` with no group or other write is
the natural owner of a directory the service only reads.

Symbolic links: the configured path is resolved first (it may be a link to the real
directory), and the directories on the resolved path are checked. Inside the directory a
link is accepted only when its target is inside the directory too. The Hugging Face cache
links its snapshots to its blobs this way, and a target inside is checked where it is. A
link that leads out of the directory is refused, because what it points at would escape
the check. Links are not followed during the walk.

What is checked is the owner and the mode bits. On Linux, a POSIX ACL that grants write to
anyone shows as the group write bit (the ACL mask), so it is refused too. Other ACLs, such
as those of macOS, are not checked. A directory that this process cannot list is not
walked: what is inside cannot be loaded by it either, and only its owner (this account or
root, else it is refused) can open it up. The check runs once, at start. A changed
directory needs a restart, like the overlay itself.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterator
from pathlib import Path

from specivo_speech.core.settings import ConfigurationError

type Lstat = Callable[[Path], os.stat_result]

_GROUP_OR_OTHER_WRITE = stat.S_IWGRP | stat.S_IWOTH
# Problems named in the message; the rest are counted.
_LISTED = 5


class NotOperatorOnly(ConfigurationError):
    """A directory the service trusts can be changed by someone other than the operator."""


def check(
    root: Path,
    what: str,
    error: type[ConfigurationError] = NotOperatorOnly,
    *,
    uid: int | None = None,
    lstat: Lstat = os.lstat,
) -> None:
    """Raise ``error`` naming the paths and the fix when ``root`` (an existing directory)
    is not operator-only (see the module). ``what`` names it (``MODELS_OVERLAY_DIR``).
    ``uid`` is the service's account (default: this process's); ``lstat`` is for tests.
    Not POSIX (no uids): nothing to check."""
    if uid is None:
        getuid = getattr(os, "getuid", None)
        if getuid is None:
            return
        uid = getuid()
    found = problems(root, uid, lstat)
    if found:
        raise error(message(root, what, uid, found))


def problems(root: Path, uid: int, lstat: Lstat = os.lstat) -> list[str]:
    """What makes ``root`` not operator-only for the account ``uid``, one line each."""
    real = root.resolve()
    found = [p for parent in reversed(real.parents) if (p := _parent_problem(parent, uid, lstat))]
    for path in _tree(real):
        found.extend(_entry_problems(path, real, uid, lstat))
    return found


def fix(root: Path, uid: int) -> str:
    """The commands that make ``root`` operator-only, for an error message."""
    return (
        f"Fix: give {root} and everything in it to the account the service runs as (uid {uid}) or to root, "
        f"and take group and other write away: sudo chown -R {uid}:{uid} DIR (or root:root) && "
        "sudo chmod -R go-w DIR, where DIR is the directory itself, or in a container the host directory "
        f"mounted at {root}. A parent directory named above: sudo chmod go-w on it (or keep the directory "
        "elsewhere). Replace a symbolic link that leads out of the directory with the file itself."
    )


def message(root: Path, what: str, uid: int, found: list[str]) -> str:
    listed = "; ".join(found[:_LISTED])
    more = f"; and {len(found) - _LISTED} more" if len(found) > _LISTED else ""
    return (
        f"{what} {root} can be changed by someone other than the operator, so it is not used: "
        f"{listed}{more}. {fix(root, uid)}"
    )


def _tree(root: Path) -> Iterator[Path]:
    """``root`` and everything in it; links are listed, not followed."""
    yield root
    for dirpath, dirnames, filenames in os.walk(root):
        base = Path(dirpath)
        for name in (*dirnames, *filenames):
            yield base / name


def _parent_problem(path: Path, uid: int, lstat: Lstat) -> str | None:
    st = lstat(path)
    owner = _owner_problem(path, st, uid)
    if owner or st.st_mode & stat.S_ISVTX:
        return owner
    return _write_problem(path, st, "a parent directory")


def _entry_problems(path: Path, root: Path, uid: int, lstat: Lstat) -> list[str]:
    try:
        st = lstat(path)
    except FileNotFoundError:  # removed while the walk ran (an install's temporary file)
        return []
    found = [p for p in (_owner_problem(path, st, uid),) if p]
    if stat.S_ISLNK(st.st_mode):  # a link's own mode bits mean nothing
        target = path.resolve()
        if not target.is_relative_to(root):
            found.append(f"{path} is a symbolic link to {target}, outside {root}")
    elif problem := _write_problem(path, st, ""):
        found.append(problem)
    return found


def _owner_problem(path: Path, st: os.stat_result, uid: int) -> str | None:
    if st.st_uid in (uid, 0):
        return None
    return f"{path} belongs to uid {st.st_uid}"


def _write_problem(path: Path, st: os.stat_result, kind: str) -> str | None:
    writers = [who for who, bit in (("its group", stat.S_IWGRP), ("others", stat.S_IWOTH)) if st.st_mode & bit]
    if not writers:
        return None
    what = f"{path} ({kind})" if kind else str(path)
    return f"{what} can be written by {' and '.join(writers)}"

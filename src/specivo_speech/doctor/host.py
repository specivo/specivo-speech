"""Checks of the process and its container: user, privileges, mounts, network (Linux)."""

from __future__ import annotations

import itertools
import os
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from specivo_speech.core import spool
from specivo_speech.doctor import Result, failed, passed, skipped, warned

PROC = Path("/proc")
_LINUX = sys.platform.startswith("linux")


def status_fields(proc: Path = PROC) -> dict[str, str]:
    """``/proc/self/status`` as a mapping; empty when it cannot be read."""
    try:
        text = (proc / "self" / "status").read_text()
    except OSError:
        return {}
    return {k.strip(): v.strip() for k, _, v in (line.partition(":") for line in text.splitlines())}


def user(euid: int | None = None) -> Result:
    euid = os.geteuid() if euid is None else euid
    if euid == 0:
        return failed("user", "runs as root")
    return passed("user", f"runs as uid {euid}")


def no_new_privs(fields: dict[str, str]) -> Result:
    value = fields.get("NoNewPrivs")
    if value is None:
        return skipped("no_new_privs", "not Linux")
    if value == "1":
        return passed("no_new_privs", "no-new-privileges is set")
    return warned("no_new_privs", "no-new-privileges is not set (security_opt: no-new-privileges:true)")


def capabilities(fields: dict[str, str]) -> Result:
    effective, bounding = fields.get("CapEff"), fields.get("CapBnd")
    if effective is None or bounding is None:
        return skipped("capabilities", "not Linux")
    if int(effective, 16):
        return failed("capabilities", f"holds capabilities (CapEff {effective}): cap_drop: [ALL]")
    if int(bounding, 16):
        return warned("capabilities", f"could regain capabilities (CapBnd {bounding}): cap_drop: [ALL]")
    return passed("capabilities", "no capabilities")


def seccomp_profile(fields: dict[str, str]) -> Result:
    value = fields.get("Seccomp")
    if value is None:
        return skipped("seccomp_profile", "not Linux")
    if value == "2":
        return passed("seccomp_profile", "the container runs under a seccomp filter")
    return warned("seccomp_profile", "no seccomp filter on the process (seccomp=unconfined?)")


def read_only_root(root: str = "/") -> Result:
    if not _LINUX:
        return skipped("read_only_root", "not Linux")
    if os.statvfs(root).f_flag & os.ST_RDONLY:
        return passed("read_only_root", "the root file system is read-only")
    return warned("read_only_root", "the root file system is writable (read_only: true)")


# Mounts of the container runtime itself: nothing of the host's is in them.
_RUNTIME_MOUNTS = ("/proc", "/sys", "/dev")
# Files a container runtime mounts one by one, which a host does not.
_RUNTIME_FILES = frozenset({"/etc/hosts", "/etc/hostname", "/etc/resolv.conf"})
# Sockets the NVIDIA container runtime mounts into every container that gets a card: the driver's
# own daemons, not a way to the host's containers or data.
_RUNTIME_SOCKETS = frozenset({"/run/nvidia-persistenced/socket", "/run/nvidia-fabricmanager/socket"})
# How far into a mounted directory to look, and at how many entries of one at most.
_SOCKET_DEPTH = 3
_SOCKET_ENTRIES = 20_000


@dataclass(frozen=True)
class _Mount:
    point: str
    filesystem: str


def mounted_sockets(proc: Path = PROC) -> Result:
    """A Unix socket mounted into the container (a Docker socket, a database's) gives whoever
    takes the process over what that socket offers: the socket itself as a mount, or one inside
    a mounted directory (``/var/run``, the host's root), up to ``_SOCKET_DEPTH`` levels down. The
    sockets of the NVIDIA driver's daemons, which come with the card, do not count. In
    a directory, sockets of the process's own user are its own, unless that user is root.

    Skipped outside a container: nothing was mounted in there, and the system's own services
    keep their sockets in ``/run``."""
    name = "mounted_sockets"
    try:
        mounts = _mounts((proc / "self" / "mountinfo").read_text())
    except OSError:
        return skipped(name, "no mountinfo")
    if not _in_container(mounts):
        return skipped(name, "not in a container")
    mounts = [mount for mount in mounts if mount.point not in _RUNTIME_SOCKETS]
    direct = [mount for mount in mounts if _is_socket(mount.point)]
    if direct:
        return failed(name, f"{len(direct)} Unix sockets are mounted in (e.g. a Docker socket)")
    found = [_holds_socket(mount.point) for mount in mounts if _is_outside_directory(mount.point)]
    if True in found:
        return failed(
            name,
            f"{found.count(True)} mounted directories hold a Unix socket (e.g. /var/run with the Docker socket)",
        )
    if None in found:
        return warned(
            name,
            f"{found.count(None)} mounted directories have too many entries to look at all of them: "
            f"no Unix socket among the first {_SOCKET_ENTRIES}",
        )
    return passed(name, "no Unix socket is mounted in")


def _mounts(mountinfo: str) -> list[_Mount]:
    """The mounts of ``/proc/self/mountinfo``: the mount point, and the file system's type (the
    first word after the `` - `` that ends the optional fields)."""
    found = []
    for line in mountinfo.splitlines():
        before, _, after = line.partition(" - ")
        fields = before.split()
        if len(fields) > 4 and after:
            found.append(_Mount(fields[4].replace("\\040", " "), after.split()[0]))
    return found


def _in_container(mounts: list[_Mount]) -> bool:
    return any(m.point in _RUNTIME_FILES or (m.point == "/" and "overlay" in m.filesystem) for m in mounts)


def _is_socket(path: str) -> bool:
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return False


def _is_outside_directory(point: str) -> bool:
    runtime = any(point == mount or point.startswith(f"{mount}/") for mount in _RUNTIME_MOUNTS)
    return point != "/" and not runtime and os.path.isdir(point)


def _holds_socket(directory: str) -> bool | None:
    """Whether a socket of another user is in ``directory``, looked at breadth first (links are
    not followed, what cannot be read is passed over); None when the search stopped at
    ``_SOCKET_ENTRIES`` without one."""
    level, left = [directory], _SOCKET_ENTRIES
    for _ in range(_SOCKET_DEPTH):
        below: list[str] = []
        for entry in itertools.chain.from_iterable(map(_entries, level)):
            left -= 1
            if left < 0:
                return None
            if _is_foreign_socket(entry):
                return True
            if entry.is_dir(follow_symlinks=False):
                below.append(entry.path)
        level = below
    return False


def _entries(directory: str) -> list[os.DirEntry[str]]:
    try:
        with os.scandir(directory) as found:
            return list(found)
    except OSError:
        return []


def _is_foreign_socket(entry: os.DirEntry[str]) -> bool:
    try:
        info = entry.stat(follow_symlinks=False)
    except OSError:
        return False
    me = os.geteuid()  # root's own sockets are the host's too
    return stat.S_ISSOCK(info.st_mode) and (info.st_uid != me or me == 0)


def _default_routes(proc: Path) -> list[str] | None:
    routes: list[str] = []
    for table in ("route", "ipv6_route"):
        try:
            text = (proc / "net" / table).read_text()
        except OSError:
            if table == "route":
                return None
            continue
        routes += _defaults_in(table, text)
    return routes


def _defaults_in(table: str, text: str) -> list[str]:
    if table == "route":
        rows = [line.split() for line in text.splitlines()[1:]]
        return [r[0] for r in rows if len(r) > 2 and r[1] == "00000000" and r[2] != "00000000"]
    rows = [line.split() for line in text.splitlines()]
    return [r[-1] for r in rows if len(r) > 9 and r[0] == "0" * 32 and r[1] == "00" and r[-1] != "lo"]


def interfaces(proc: Path = PROC) -> list[str]:
    try:
        lines = (proc / "net" / "dev").read_text().splitlines()[2:]
    except OSError:
        return []
    return sorted(line.split(":", 1)[0].strip() for line in lines if ":" in line)


def network_reach(process: str, proc: Path = PROC) -> Result:
    """A process that needs no outside network (the media daemon) should have no default
    route: its network then reaches only the database."""
    name = "network_reach"
    routes = _default_routes(proc)
    if routes is None:
        return skipped(name, "not Linux")
    names = [n for n in interfaces(proc) if n != "lo"]
    detail = f"interfaces {', '.join(names) or 'none'}; default route via {', '.join(routes) or 'none'}"
    if routes and process == "media":
        return warned(name, f"{detail}: the media daemon can reach beyond its database network (internal: true)")
    return passed(name, detail)


def world_writable(path: str | None, name: str = "scratch_dir") -> Result:
    if not path:
        return skipped(name, "not set")
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return skipped(name, "does not exist yet")
    if mode & stat.S_IWOTH:
        return failed(name, "other users may write into it")
    return passed(name, "only its owner (and group) may write")


def upload_spool(path: Path | None, max_upload_bytes: int) -> Result:
    """The directory the API spools uploads to (``TMPDIR``, or the system's temporary
    directory): writable (else the API does not start), with room for one upload of the
    largest size."""
    name = "upload_spool"
    try:
        directory = path or Path(tempfile.gettempdir())
    except FileNotFoundError:
        return failed(name, "no writable temporary directory: set TMPDIR to a volume")
    which = "TMPDIR" if path is not None else "TMPDIR is not set; the system's temporary directory"
    if (why := spool.problem(directory)) is not None:
        return failed(name, f"{which} {why}")
    if shutil.disk_usage(directory).free < max_upload_bytes:
        return warned(name, f"{which} has less free room than one upload of MAX_UPLOAD_BYTES needs")
    return passed(name, f"{which} is writable, with room for the largest upload")

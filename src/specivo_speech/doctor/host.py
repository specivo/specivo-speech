"""Checks of the process and its container: user, privileges, mounts, network (Linux)."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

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


def mounted_sockets(proc: Path = PROC) -> Result:
    """A Unix socket bind-mounted into the container (a Docker socket, a database's) gives
    whoever takes the process over what that socket offers."""
    try:
        lines = (proc / "self" / "mountinfo").read_text().splitlines()
    except OSError:
        return skipped("mounted_sockets", "no mountinfo")
    found = []
    for line in lines:
        parts = line.split()
        if len(parts) < 5:
            continue
        point = parts[4].replace("\\040", " ")
        try:
            if stat.S_ISSOCK(os.stat(point).st_mode):
                found.append(point)
        except OSError:
            continue
    if found:
        return failed("mounted_sockets", f"{len(found)} Unix sockets are mounted in (e.g. a Docker socket)")
    return passed("mounted_sockets", "no Unix socket is mounted in")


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

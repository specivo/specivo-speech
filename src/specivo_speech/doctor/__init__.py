"""``specivo-speech doctor``: the hardening checklist, checked from inside a process's
container (added in 0.3.0). Each check returns a ``Result``; ``cli/doctor.py`` runs those
that apply to the process and prints them. Nothing printed holds a secret, a connection
string or a host name."""

from __future__ import annotations

import enum
from dataclasses import dataclass

PROCESSES = ("api", "daemon", "media", "realtime", "housekeeper", "local")


class Status(enum.StrEnum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(frozen=True)
class Result:
    name: str
    status: Status
    detail: str
    # Under ``--strict``, a SKIP of this check fails too (it could not be shown to hold).
    strict: bool = False


def passed(name: str, detail: str) -> Result:
    return Result(name, Status.PASS, detail)


def warned(name: str, detail: str) -> Result:
    return Result(name, Status.WARN, detail)


def failed(name: str, detail: str) -> Result:
    return Result(name, Status.FAIL, detail)


def skipped(name: str, detail: str, *, strict: bool = False) -> Result:
    return Result(name, Status.SKIP, detail, strict)

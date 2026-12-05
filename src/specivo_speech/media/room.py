"""Free room in a media daemon's scratch directory, checked before work that writes there.

One check for every step of the ``media`` pool: before the input is copied in (its
size, and for a recognition copy its largest output), and once the input is probed,
for what a conversion or an edit writes (outputs and their checked copies, an edit's
working PCM). Too little room is ``ScratchFull``: the job is retried later, with no
attempt counted as a failure of the file.

The check is not a reservation. A media daemon runs one job at a time and each media
daemon gets a scratch volume of its own (``SCRATCH_DIR`` never shared between media
daemons; the compose examples give each its own volume), so nothing else writes to the
volume between the check and the writes. Two daemons on one volume could both pass and
together fill it; their tools then fail on a full disk and the jobs are retried.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from specivo_speech.core.errors import ScratchFull

# Room the scratch directory keeps free besides what a step writes.
SLACK_BYTES = 64 * 1024 * 1024


def require_room(directory: Path, needed: int, what: str = "the job") -> None:
    """``ScratchFull`` unless ``directory``'s file system has ``needed`` bytes plus
    ``SLACK_BYTES`` free."""
    total = needed + SLACK_BYTES
    free = shutil.disk_usage(directory).free
    if free < total:
        raise ScratchFull(f"scratch has {free} bytes free, {what} needs {total}")

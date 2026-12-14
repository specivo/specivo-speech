"""Remote engines: recognisers that call a vendor's speech API (added in 0.4.0).

``contract`` is what a remote adapter is beyond the stage protocol; ``transcriptions`` the
generic adapter (``remote-audio-transcriptions``). ``ADAPTERS`` maps a catalogue entry's
``adapter`` to the adapter's class and its check of the entry's options. A remote adapter
is made per job with the job's credential (``workers.remote_job``), never by the model pool.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from specivo_speech.engines.remote import transcriptions
from specivo_speech.registry.catalogue import Catalogue, ModelEntry
from specivo_speech.stages.types import RecognizerCapabilities


@dataclass(frozen=True)
class RemoteAdapter:
    name: str
    make: Callable[..., Any]  # (entry, credential, transport, dispatch) -> the recogniser
    check: Callable[[ModelEntry], str | None]  # why an entry cannot run on it, or None
    capabilities: Callable[[ModelEntry], RecognizerCapabilities]  # before a credential is opened


ADAPTERS: dict[str, RemoteAdapter] = {
    transcriptions.NAME: RemoteAdapter(
        transcriptions.NAME,
        transcriptions.AudioTranscriptionsRecognizer,
        transcriptions.check_entry,
        transcriptions.capabilities_of,
    ),
}


def problem(entry: ModelEntry) -> str | None:
    """Why the remote entry cannot run here (an unknown adapter, bad options), or None."""
    adapter = ADAPTERS.get(entry.adapter)
    if adapter is None:
        return f"no remote adapter '{entry.adapter}'"
    return adapter.check(entry)


def runnable(catalogue: Catalogue) -> list[ModelEntry]:
    """The catalogue's remote entries an adapter here can run."""
    return [e for e in catalogue if e.location == "remote" and problem(e) is None]

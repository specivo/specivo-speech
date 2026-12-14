"""The model pool: a worker's stage adapters and their models, kept within a memory budget.

The pool holds every kind of model a job's plan names (recognisers, one aligner per
language, the diarizer, the voice activity model), one adapter per catalogue entry, and
keeps them loaded after the job, so the next job that needs the same model does not load
it again. What stays loaded is decided by:

- **The budget.** Each loaded model counts its catalogue ``memory_mb`` (what it holds
  after loading: weights and runtime) for the device it loads on (the deployment overlay
  corrects an estimate). On top of that, a load leaves room for the decode working
  memory (``decode_mb``) of the running job: the largest one among the job's models,
  never summed (a job's stages run one after the other), and only the job's models, not
  the others kept loaded. A model that is already loaded gets room for its own. Models on the CPU or Apple's MPS count
  against the host budget (``WORKER_MEMORY_BUDGET_MB``; by default ``HOST_SHARE`` of the
  container's memory limit, or of the machine's memory); models on a CUDA card against
  the GPU budget (``WORKER_GPU_MEMORY_BUDGET_MB``; by default ``GPU_SHARE`` of the card).
  A model that does not fit makes room first: loaded models are unloaded until it does.
- **Eviction order.** The models the running job does not use go first; among the rest,
  the one with the least credit. A model's credit is set at every use to the pool's
  inflation value plus its load cost (the seconds its last load took; an estimate from
  its size before it has loaded once). Unloading a model raises the inflation value to
  its credit. This is GreedyDual: least recently used, weighted by what a reload costs,
  so a model that is slow to load stays longer than one that is quick.
- **Aligners.** At most ``aligners_kept`` aligners (languages) stay loaded; loading one
  more unloads the least valuable other aligner first.
- **Warm models** (``WARM_MODELS``) are loaded at start and never unloaded.
- **Idle unload.** ``unload_idle`` unloads every model (warm ones excepted) not used for
  ``MODEL_IDLE_UNLOAD_SECS``.

After unloading, the memory is given back: each adapter drops its model and frees the
device caches, then the pool collects garbage and, on Linux with glibc, calls
``malloc_trim`` (``engines.memory``).

A model that can never fit (its need above the budget left beside the warm models) is
not in ``loadable()``, so the worker does not register it and the planner does not route
to it here; ``left_out()`` names it and ``warn_left_out()`` logs it once. Every model comes
from the catalogue and is loaded from its directory under ``MODELS_DIR``; one that is not
installed fails to load with ``ModelNotInstalled``.

The pool serves one job at a time (the worker runs one). In the local profile recognize
calls use the same pool as guests of that job (``using``): a guest holds its model loaded
for one call, its load never unloads a model of the running job, and a job that needs the
room waits until the guest is done. A lock keeps loads and unloads apart. It is held across a
model load, which can take minutes, so what only reads (``loaded_ids``), a guest whose model
is loaded, and ``unload_idle`` never wait for it.
"""

from __future__ import annotations

import logging
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from specivo_speech.core import metrics, tracing
from specivo_speech.core.error_text import OwnMessage, safe_error
from specivo_speech.engines import memory
from specivo_speech.engines.left_out import LeftOut, size_settings
from specivo_speech.registry import installed
from specivo_speech.registry.catalogue import Catalogue, ModelEntry, UnknownModel, primary
from specivo_speech.stages.errors import PermanentStageError
from specivo_speech.stages.protocols import StageContext
from specivo_speech.stages.types import AdapterInfo, AudioRef, RecognizerCapabilities, RecSegment

if TYPE_CHECKING:
    from specivo_speech.core.settings import DaemonSettings

log = logging.getLogger("daemon.model_pool")

Kind = Literal["vad", "recognizer", "aligner", "diarizer"]

# Share of the container's (or machine's) memory the host budget takes by default; the
# rest is the process itself, the libraries and the operating system.
HOST_SHARE = 0.75
# Share of a CUDA card's memory the GPU budget takes by default.
GPU_SHARE = 0.9
# Load cost of a model that has not loaded yet: its memory at this many MB per second.
ESTIMATED_LOAD_MB_PER_SEC = 500.0
# The Whisper batch (chunks decoded at once) the catalogue's ``decode_mb`` of a Whisper model
# was measured at: its decode memory grows in step with the batch, so the pool scales it by
# ``WHISPER_BATCH_SIZE`` over this.
DECODE_BATCH_SIZE = 16
# The GigaAM batch its catalogue ``decode_mb`` was measured at: the engine's default
# (``gigaam_asr.DEFAULT_BATCH_SIZE``). Up to it the decode memory follows the recording's
# length more than the batch (a batch of 1 needed as much as 4), so the figure stays; a
# larger ``GIGAAM_BATCH_SIZE`` scales it in proportion (measured: 8 and 16 stay below that).
GIGAAM_DECODE_BATCH_SIZE = 4
# Memory domains: what a model's memory counts against.
HOST, GPU = "host", "gpu"
# The order ``loaded_ids`` lists kinds in (the recogniser first: the worker's main model).
_KIND_ORDER = ("recognizer", "aligner", "diarizer", "vad")


def _silero() -> Any:
    from specivo_speech.engines.silero import SileroVad

    return SileroVad()


def _whisper() -> Any:
    from specivo_speech.engines.whisper import WhisperRecognizer

    return WhisperRecognizer()


def _gigaam() -> Any:
    from specivo_speech.engines.gigaam_asr import GigaAMRecognizer

    return GigaAMRecognizer()


def _aligner() -> Any:
    from specivo_speech.engines.align import Wav2Vec2Aligner

    return Wav2Vec2Aligner()


def _pyannote() -> Any:
    from specivo_speech.engines.diarize import PyannoteDiarizer

    return PyannoteDiarizer()


# The adapter of each catalogue ``adapter`` name.
ADAPTERS: dict[str, Callable[[], Any]] = {
    "silero-vad": _silero,
    "faster-whisper": _whisper,
    "gigaam": _gigaam,
    "wav2vec2-align": _aligner,
    "pyannote": _pyannote,
}


class ModelDoesNotFit(OwnMessage, RuntimeError):
    """A model needs more memory than the budget leaves beside the warm models."""


def _labels(slot: _Slot) -> tuple[str, str]:
    """``model`` and ``device`` of the ``speech_model_*`` metrics."""
    return metrics.label(slot.entry.id), metrics.label(slot.device)


def domain_of(device: str) -> str:
    """What a model on ``device`` counts against: a CUDA card, or the host's memory
    (the CPU, and Apple's MPS, which shares it)."""
    return GPU if device.startswith("cuda") else HOST


def need_mb(entry: ModelEntry, device: str) -> int:
    """The catalogue's memory for ``device`` (``cuda:1`` reads ``cuda``); the least it
    lists when the device is not listed."""
    listed = entry.device(device.split(":", 1)[0])
    return listed.memory_mb if listed is not None else entry.cost()


def decode_mb(
    entry: ModelEntry,
    device: str,
    whisper_batch_size: int = DECODE_BATCH_SIZE,
    gigaam_batch_size: int = GIGAAM_DECODE_BATCH_SIZE,
) -> int:
    """The decode working memory for ``device`` (0: the catalogue states none). A Whisper
    model's grows with the batch: the catalogue's figure is for ``DECODE_BATCH_SIZE`` chunks.
    GigaAM's is for ``GIGAAM_DECODE_BATCH_SIZE`` and grows only above it."""
    listed = entry.device(device.split(":", 1)[0])
    mb = (listed.decode_mb or 0) if listed is not None else 0
    if entry.adapter == "faster-whisper":
        return -(-mb * whisper_batch_size // DECODE_BATCH_SIZE)
    if entry.adapter == "gigaam" and gigaam_batch_size > GIGAAM_DECODE_BATCH_SIZE:
        return -(-mb * gigaam_batch_size // GIGAAM_DECODE_BATCH_SIZE)
    return mb


@dataclass(frozen=True)
class Budget:
    """Memory in MB the pool may fill. ``host_mb`` None: no limit. ``gpu_mb`` None:
    ``GPU_SHARE`` of the card, read at the first model on it (no limit when unknown).
    ``source`` says where the host figure came from (for the start-up log)."""

    host_mb: int | None = None
    gpu_mb: int | None = None
    source: str = "no limit"

    @classmethod
    def from_settings(
        cls,
        host_mb: int,
        gpu_mb: int,
        limit: Callable[[], memory.MemoryLimit | None] | None = memory.memory_limit,
        setting: str = "WORKER_MEMORY_BUDGET_MB",
    ) -> Budget:
        """``host_mb`` / ``gpu_mb`` as configured (``setting`` names the host one in the
        log); 0 means ``GPU_SHARE`` of the card, and for the host ``HOST_SHARE`` of what
        ``limit`` finds, or no limit when ``limit`` is None (the realtime worker)."""
        gpu = gpu_mb if gpu_mb > 0 else None
        if host_mb > 0:
            return cls(host_mb, gpu, setting)
        if limit is None:
            return cls(None, gpu)
        found = limit()
        if found is None:
            return cls(None, gpu, "no limit (the memory size is unknown)")
        where = "the container's limit" if found.source == "cgroup" else "the machine's memory"
        return cls(int(found.mb * HOST_SHARE), gpu, f"{HOST_SHARE:.0%} of {where} ({found.mb} MB)")


@dataclass
class _Slot:
    """One catalogue entry's adapter and its place in the pool."""

    entry: ModelEntry
    adapter: Any
    device: str
    need_mb: int
    domain: str
    decode_mb: int = 0
    loaded: bool = False
    pinned: bool = False
    credit: float = 0.0
    last_used: float = 0.0
    load_secs: float | None = None  # the slowest load seen
    guests: int = 0  # calls that hold the model loaded (``ModelPool.using``)

    @property
    def kind(self) -> str:
        return self.entry.kind

    def cost(self) -> float:
        """Seconds a reload costs: the slowest load seen, else an estimate from the size."""
        if self.load_secs is not None:
            return max(self.load_secs, 0.01)
        return self.need_mb / ESTIMATED_LOAD_MB_PER_SEC


@dataclass
class PoolStats:
    """Counts per model id since the start: loads, and unloads by reason."""

    loads: Counter[str] = field(default_factory=Counter)
    evictions: Counter[str] = field(default_factory=Counter)
    idle_unloads: Counter[str] = field(default_factory=Counter)


@dataclass
class ModelPool:
    device: str
    compute_type: str
    catalogue: Catalogue
    models_dir: Path
    diarize_device: str | None = None
    budget: Budget = field(default_factory=Budget)
    warm: Sequence[str] = ()
    aligners_kept: int = 2
    # Chunks a Whisper recogniser decodes at once (``WHISPER_BATCH_SIZE``; the realtime
    # worker decodes one window): its decode memory is counted in proportion.
    whisper_batch_size: int = DECODE_BATCH_SIZE
    # GigaAM's batch (``GIGAAM_BATCH_SIZE``, else the engine's default): a larger one than
    # the catalogue's figure was measured at counts more decode memory.
    gigaam_batch_size: int = GIGAAM_DECODE_BATCH_SIZE
    adapters: Mapping[str, Callable[[], Any]] = field(default_factory=lambda: dict(ADAPTERS))
    # Remote models this worker may run (``REMOTE_ENGINES_ENABLED``; ``engines.remote``):
    # registered with the loadable ones, never loaded here (the job makes their adapter).
    remote: tuple[str, ...] = ()
    clock: Callable[[], float] = time.monotonic
    gpu_probe: Callable[[str], int | None] = memory.gpu_memory_mb
    stats: PoolStats = field(default_factory=PoolStats)
    _slots: dict[str, _Slot] = field(default_factory=dict)
    _warned: set[str] = field(default_factory=set)  # ids ``warn_left_out`` has named
    _job: frozenset[str] = frozenset()
    _inflation: float = 0.0
    _gpu_mb: int | None = None
    _gpu_known: bool = False
    _lock: threading.RLock = field(default_factory=threading.RLock)
    # Guards ``_Slot.guests`` and the step from loaded to unloaded; held for moments only.
    _guests: threading.Condition = field(default_factory=threading.Condition)

    @classmethod
    def from_settings(
        cls, settings: DaemonSettings, catalogue: Catalogue, budget: Budget, remote: tuple[str, ...] = ()
    ) -> ModelPool:
        """An inference daemon's pool (``WARM_MODELS`` not loaded yet)."""
        gigaam = settings.gigaam_batch_size
        return cls(
            device=settings.device,
            compute_type=settings.compute_type,
            catalogue=catalogue,
            remote=remote,
            models_dir=settings.models_dir,
            diarize_device=settings.diarize_device,
            budget=budget,
            warm=settings.warm_model_ids(),
            aligners_kept=settings.aligners_kept,
            whisper_batch_size=settings.whisper_batch_size,
            gigaam_batch_size=gigaam if gigaam is not None else GIGAAM_DECODE_BATCH_SIZE,
        )

    # -- what the worker asks --------------------------------------------------

    def loaded_ids(self) -> list[str]:
        """Every model loaded now, the recognisers first (the worker's row, and the
        affinity of its claims)."""
        loaded = [s for s in list(self._slots.values()) if s.loaded]
        return [s.entry.id for s in sorted(loaded, key=lambda s: (_KIND_ORDER.index(s.kind), s.entry.id))]

    def loadable(self) -> list[str]:
        """The catalogue ids this worker can load: installed, adapter importable, listed
        for the device it would load them on (diarizers: the diarization device;
        everything else: the worker's device), and small enough for the budget left
        beside the warm models; then the remote models this worker may run."""
        local = [e.id for e in self._installed() if self._fits_ever(e)]
        return local + [i for i in self.remote if i in self.catalogue and i not in local]

    def left_out(self) -> list[LeftOut]:
        """The models ``loadable`` would list but for their size."""
        found = []
        for entry in self._installed():
            device = self._device_for(entry.kind)
            need, reserve, room = self._demand(entry)
            budget = self._budget(domain_of(device))
            if room is not None and budget is not None and need + reserve > room:
                own = reserve == self._decode_of(entry, device)
                decoder = entry if own else self._largest_warm(domain_of(device))
                batches = {"faster-whisper": self.whisper_batch_size}
                if self.gigaam_batch_size > GIGAAM_DECODE_BATCH_SIZE:
                    batches["gigaam"] = self.gigaam_batch_size
                names = size_settings(decoder.adapter, batches, domain_of(device) == GPU, room < budget)
                found.append(LeftOut(entry.id, device, need, reserve, room, budget, names, None if own else decoder.id))
        return found

    def warn_left_out(self) -> None:
        """Log each model ``left_out`` names, once (one installed later at the next call)."""
        for model in self.left_out():
            if model.model_id not in self._warned:
                self._warned.add(model.model_id)
                log.warning("%s", model)

    def _largest_warm(self, domain: str) -> ModelEntry:
        """The warm model in ``domain`` with the most decode memory."""
        warm = (s for s in self._slots.values() if s.pinned and s.domain == domain)
        return max(warm, key=lambda s: s.decode_mb).entry

    def _installed(self) -> list[ModelEntry]:
        """The local models installed here for the device they would load on, whatever their size."""
        diarize = self.diarize_device or self.device
        found = set(installed.loadable_ids(self.catalogue, self.models_dir, [self.device]))
        if diarize != self.device:
            found = {i for i in found if self.catalogue.entries[i].kind != "diarizer"}
            found |= {
                i
                for i in installed.loadable_ids(self.catalogue, self.models_dir, [diarize])
                if self.catalogue.entries[i].kind == "diarizer"
            }
        return [e for e in self.catalogue if e.id in found]

    def loadable_entries(self) -> list[ModelEntry]:
        """The catalogue entries of ``loadable()``."""
        return [self.catalogue.entries[model_id] for model_id in self.loadable()]

    def prime_metrics(self, entries: list[ModelEntry]) -> None:
        """``speech_model_load_seconds`` of each of ``entries`` on the device it loads on, at 0."""
        metrics.prime(metrics.MODEL_LOAD_SECONDS, [(e.id, self._device_for(e.kind)) for e in entries])

    def assume_warm(self) -> None:
        """Count the warm models as held without loading them (``doctor``)."""
        for model_id in self.warm:
            self._slot(self.catalogue.require(model_id).kind, model_id).pinned = True

    def load_warm(self) -> None:
        """Load and pin ``warm`` (at start). Raises ``ModelDoesNotFit`` when they do not
        fit together, and whatever a load raises (``ModelNotInstalled``, ...)."""
        loadable = set(self.loadable())
        # The warm models are all "the job" here: the largest decode memory among them is
        # reserved for each load, so the answer does not depend on their order.
        with self._lock:
            self._job = frozenset(self.warm)
        try:
            self._load_each_warm(loadable)
        finally:
            with self._lock:
                self._job = frozenset()

    def _load_each_warm(self, loadable: set[str]) -> None:
        for model_id in self.warm:
            try:
                self._load_warm_one(model_id, model_id in loadable)
            except Exception:
                log.error("Warm model %s could not be loaded", model_id)  # the caller logs why
                raise

    def _load_warm_one(self, model_id: str, loadable: bool) -> None:
        entry = self.catalogue.require(model_id)
        if not loadable and self._fits_ever(entry):
            raise ModelDoesNotFit(
                f"WARM_MODELS: {model_id} cannot load on this worker: not installed, licence not "
                f"accepted, or not listed for its device ('specivo-speech models list' shows why)"
            )
        slot = self._slot(entry.kind, model_id)
        with self._lock:
            if not self._fits_ever(entry, slot):
                raise ModelDoesNotFit(
                    f"WARM_MODELS: {model_id} needs {slot.need_mb} MB and {slot.decode_mb} MB to decode; "
                    f"the {slot.domain} budget leaves {self._room_beside_pinned(slot.domain)} MB"
                )
            slot.pinned = True
        self._ensure(slot)

    def unload_idle(self, idle_secs: float) -> list[str]:
        """Unload the models (warm ones excepted) not used for ``idle_secs`` (0: none).
        Nothing while a model loads: the next round does it."""
        if idle_secs <= 0 or not self._lock.acquire(blocking=False):
            return []
        try:
            now = self.clock()
            idle = self._retire(lambda s: now - s.last_used >= idle_secs)
            for slot in idle:
                self._unload(slot)
                self.stats.idle_unloads[slot.entry.id] += 1
                metrics.MODEL_EVICTIONS.labels(*_labels(slot), "idle").inc()
                log.info("Model %s unloaded after %.0fs without use; %s", slot.entry.id, now - slot.last_used, self)
            if idle:
                memory.trim_process_memory()
        finally:
            self._lock.release()
        return [s.entry.id for s in idle]

    def _retire(self, unused: Callable[[_Slot], bool]) -> list[_Slot]:
        """The loaded models ``unused`` picks, taken out of use (the caller unloads them):
        not the warm ones, and none a guest holds."""
        with self._guests:
            found = [s for s in self._slots.values() if s.loaded and not s.pinned and not s.guests and unused(s)]
            for slot in found:
                slot.loaded = False
        return found

    def used_mb(self, domain: str = HOST) -> int:
        with self._lock:
            return sum(s.need_mb for s in self._slots.values() if s.loaded and s.domain == domain)

    def __str__(self) -> str:
        """Memory in use per budget, for the log: ``host 2550/12288 MB (3 models)``."""
        parts = []
        for domain in (HOST, GPU):
            slots = [s for s in self._slots.values() if s.loaded and s.domain == domain]
            if not slots and domain == GPU:
                continue
            limit = self._budget(domain) if domain == HOST or self._gpu_known else None
            parts.append(
                f"{domain} {sum(s.need_mb for s in slots)}/{limit if limit is not None else '-'} MB "
                f"({len(slots)} model{'s' if len(slots) != 1 else ''})"
            )
        return ", ".join(parts)

    # -- what a job's plan asks ------------------------------------------------

    def expect(self, model_ids: Iterable[str]) -> None:
        """The models the job about to run uses: unloaded last while it runs."""
        with self._lock:
            self._job = frozenset(model_ids)

    def job_done(self) -> None:
        """The job ended: its loaded models count as used now (a model used early in a
        long job is not idle at its end), and none is preferred any more."""
        with self._lock:
            now = self.clock()
            for slot in self._slots.values():
                if slot.loaded and slot.entry.id in self._job:
                    slot.last_used = now
            self._job = frozenset()
        # A job's decode frees much more than it keeps; give it back even when no model
        # is unloaded (glibc keeps it in its arenas otherwise).
        memory.trim_process_memory()

    def adapter(self, kind: Kind, model_id: str | None = None) -> Any:
        """The adapter of ``model_id`` (made, not loaded)."""
        return self._slot(kind, model_id).adapter

    def recognizer_capabilities(self, model_id: str) -> RecognizerCapabilities:
        """What the recogniser ``model_id`` does (its adapter made, not loaded). Its
        catalogue entry's ``max_chunk_ms`` shortens the adapter's window when it is lower:
        a model that decodes the end of a full window badly gets shorter chunks. A longer
        value, or one on a recogniser without a window (whole file), is ignored."""
        slot = self._slot("recognizer", model_id)
        caps: RecognizerCapabilities = slot.adapter.capabilities()
        listed = slot.entry.capability("max_chunk_ms")
        if listed is None or caps.max_chunk_ms is None:
            return caps
        if listed >= caps.max_chunk_ms:
            log.debug("max_chunk_ms %s of %s ignored: the engine's window is %s", listed, model_id, caps.max_chunk_ms)
            return caps
        return replace(caps, max_chunk_ms=listed)

    def aligner(self, models: Mapping[str, str], *, skip_uncovered: bool = False) -> PooledAligner:
        """The aligner of a job: the plan's model per language, each one loaded through
        the pool when its language comes. ``skip_uncovered``: segments of a language
        without a model keep no words (word timings ``preferred``); else they fail the
        stage with ``alignment_unavailable``."""
        for model_id in models.values():
            self._entry("aligner", model_id)
        return PooledAligner(self, dict(models), skip_uncovered=skip_uncovered)

    def load(self, kind: Kind, model_id: str | None = None) -> None:
        """Make ``model_id`` loaded (room is made first) and count it as used now."""
        self._ensure(self._slot(kind, model_id))

    @contextmanager
    def using(self, kind: Kind, model_id: str) -> Generator[Any]:
        """The loaded adapter of ``model_id`` for one call beside the running job: it stays
        loaded until the block ends. ``ModelDoesNotFit`` when loading it would need the room
        of the job's models."""
        slot = self._slots.get(model_id) or self._slot(kind, model_id)
        if not self._enter(slot):
            with self._lock:  # nothing is unloaded while it is held
                self._ensure(slot, guest=True)
                self._enter(slot)
        try:
            yield slot.adapter
        finally:
            with self._guests:
                slot.guests -= 1
                slot.last_used = self.clock()
                self._guests.notify_all()

    def _enter(self, slot: _Slot) -> bool:
        """Hold ``slot`` as a guest; False when it is not loaded."""
        with self._guests:
            if slot.loaded:
                slot.guests += 1
            return slot.loaded

    # -- inside ----------------------------------------------------------------

    def _ensure(self, slot: _Slot, *, guest: bool = False) -> None:
        with self._lock:
            evictions = self.stats.evictions.total()
            if not slot.loaded:
                self._make_room(slot, guest=guest)
            elif not guest:  # others may have filled its decode room since it was loaded
                self._evict_until(slot, slot.decode_mb)  # its own: the job's other models see to theirs
            if self.stats.evictions.total() > evictions:
                memory.trim_process_memory()
            if not slot.loaded:
                self._load(slot)
            self._use(slot)

    def _slot(self, kind: Kind | str, model_id: str | None) -> _Slot:
        entry = self._entry(kind, model_id)
        with self._lock:
            slot = self._slots.get(entry.id)
            if slot is None:
                device = self._device_for(entry.kind)
                factory = self.adapters.get(entry.adapter)
                if factory is None:
                    raise UnknownModel(f"no adapter '{entry.adapter}' on this worker")
                decode = self._decode_of(entry, device)
                slot = _Slot(entry, factory(), device, need_mb(entry, device), domain_of(device), decode)
                self._slots[entry.id] = slot
            return slot

    def _entry(self, kind: str, model_id: str | None) -> ModelEntry:
        entry = self.catalogue.get(model_id or "")
        if entry is None:
            raise UnknownModel(f"model '{model_id}' is not in the catalogue")
        if entry.kind != kind:
            raise UnknownModel(f"model '{model_id}' is a {entry.kind}, not a {kind}")
        return entry

    def _device_for(self, kind: str) -> str:
        return (self.diarize_device or self.device) if kind == "diarizer" else self.device

    def _budget(self, domain: str) -> int | None:
        if domain == HOST:
            return self.budget.host_mb
        if not self._gpu_known:
            self._gpu_known = True
            if self.budget.gpu_mb is not None:
                self._gpu_mb = self.budget.gpu_mb
            else:
                card = self.gpu_probe(self.device if self.device.startswith("cuda") else self.diarize_device or "cuda")
                self._gpu_mb = int(card * GPU_SHARE) if card is not None else None
                log.info(
                    "GPU memory budget: %s",
                    f"{self._gpu_mb} MB ({GPU_SHARE:.0%} of {card} MB)" if card else "no limit (card size unknown)",
                )
        return self._gpu_mb

    def _room_beside_pinned(self, domain: str, but: _Slot | None = None) -> int | None:
        budget = self._budget(domain)
        if budget is None:
            return None
        pinned = sum(s.need_mb for s in self._slots.values() if s.pinned and s.domain == domain and s is not but)
        return budget - pinned

    def _fits_ever(self, entry: ModelEntry, slot: _Slot | None = None) -> bool:
        need, reserve, room = self._demand(entry, slot)
        return room is None or need + reserve <= room

    def _demand(self, entry: ModelEntry, slot: _Slot | None = None) -> tuple[int, int, int | None]:
        """What ``entry`` holds once loaded, the decode memory to keep free beside it, and the
        budget left beside the warm models (None: no limit)."""
        device = self._device_for(entry.kind)
        own = slot or self._slots.get(entry.id)
        room = self._room_beside_pinned(domain_of(device), but=own)
        # A pinned model's decode memory is reserved whenever a job uses it, and it never
        # goes: count the largest one beside the model's own.
        pinned = max(
            (s.decode_mb for s in self._slots.values() if s.pinned and s is not own and s.domain == domain_of(device)),
            default=0,
        )
        return need_mb(entry, device), max(self._decode_of(entry, device), pinned), room

    def _decode_of(self, entry: ModelEntry, device: str) -> int:
        return decode_mb(entry, device, self.whisper_batch_size, self.gigaam_batch_size)

    def _decode_reserve(self, wanted: _Slot, *, guest: bool = False) -> int:
        """The decode working memory to leave free in ``wanted``'s domain: the largest
        ``decode_mb`` among the running job's models there and ``wanted`` itself; for a
        guest, which decodes while the job does, its own besides the job's."""
        reserve = 0 if guest else wanted.decode_mb
        for model_id in self._job:
            entry = self.catalogue.get(model_id)
            if entry is None:
                continue
            device = self._device_for(entry.kind)
            if domain_of(device) == wanted.domain:
                reserve = max(reserve, self._decode_of(entry, device))
        return reserve + wanted.decode_mb if guest else reserve

    def _make_room(self, slot: _Slot, *, guest: bool = False) -> None:
        """Unload models until ``slot`` fits: aligners past ``aligners_kept`` first, then
        whatever the budget needs. Raises ``ModelDoesNotFit`` when unloading every model
        that may go is not enough; then nothing is unloaded."""
        self._check_room(slot, guest)
        if slot.kind == "aligner":
            while self._count_loaded("aligner") >= max(self.aligners_kept, 1):
                victim = self._victim(slot, kind="aligner")
                if victim is None:
                    break
                self._evict(victim, slot, "aligners kept")
        reserve = self._decode_reserve(slot, guest=guest)
        if not self._evict_until(slot, slot.need_mb + reserve, guest=guest):
            raise ModelDoesNotFit(
                f"{slot.entry.id} needs {slot.need_mb} MB and {reserve} MB to decode; the {slot.domain} budget is "
                f"{self._budget(slot.domain)} MB and {self.used_mb(slot.domain)} MB are held by models that stay"
            )

    def _evict_until(self, slot: _Slot, extra_mb: int, *, guest: bool = False) -> bool:
        """Unload models, never ``slot``, until ``extra_mb`` more fit its budget; False when
        they do not fit and no other model may go."""
        budget = self._budget(slot.domain)
        while budget is not None and self.used_mb(slot.domain) + extra_mb > budget:
            victim = self._victim(slot, domain=slot.domain, guest=guest)
            if victim is None:
                return False
            self._evict(victim, slot, "memory budget")
        return True

    def _check_room(self, slot: _Slot, guest: bool) -> None:
        """Raise ``ModelDoesNotFit`` when ``slot`` would not fit even with every model that
        may go unloaded, before anything is unloaded for it."""
        budget = self._budget(slot.domain)
        if budget is None:
            return
        staying = sum(
            s.need_mb
            for s in self._slots.values()
            if s.loaded and s.domain == slot.domain and (s is slot or self._stays(s, guest))
        )
        reserve = self._decode_reserve(slot, guest=guest)
        if staying + slot.need_mb + reserve > budget:
            raise ModelDoesNotFit(
                f"{slot.entry.id} needs {slot.need_mb} MB and {reserve} MB to decode; the {slot.domain} "
                f"budget is {budget} MB and {staying} MB are held by models that stay"
            )

    def _count_loaded(self, kind: str) -> int:
        return sum(1 for s in self._slots.values() if s.loaded and s.kind == kind)

    def _stays(self, slot: _Slot, guest: bool) -> bool:
        """``slot`` is not unloaded for another model: a warm one; for a guest also one of
        the running job, or one another guest holds (a job waits for that one)."""
        return slot.pinned or (guest and (slot.entry.id in self._job or slot.guests > 0))

    def _victim(
        self, wanted: _Slot, *, kind: str | None = None, domain: str | None = None, guest: bool = False
    ) -> _Slot | None:
        """The model to unload for ``wanted``, taken out of use: one the job does not use
        before one it does, then the least credit, then the least recently used. When only
        models that guests hold are left, a job waits for one to be given back."""
        with self._guests:
            while True:
                candidates = [
                    s
                    for s in self._slots.values()
                    if s.loaded
                    and not self._stays(s, guest)
                    and s is not wanted
                    and (kind is None or s.kind == kind)
                    and (domain is None or s.domain == domain)
                ]
                free = [s for s in candidates if not s.guests]
                if free:
                    victim = min(free, key=lambda s: (s.entry.id in self._job, s.credit, s.last_used))
                    victim.loaded = False
                    return victim
                if not candidates:
                    return None
                self._guests.wait()

    def _evict(self, victim: _Slot, wanted: _Slot, why: str) -> None:
        self._inflation = max(self._inflation, victim.credit)
        self._unload(victim)
        self.stats.evictions[victim.entry.id] += 1
        metrics.MODEL_EVICTIONS.labels(*_labels(victim), "room").inc()
        log.info("Model %s unloaded to make room for %s (%s); %s", victim.entry.id, wanted.entry.id, why, self)

    def _unload(self, slot: _Slot) -> None:
        try:
            slot.adapter.unload()
        except Exception as exc:
            log.warning("Unloading %s failed: %s", slot.entry.id, safe_error(exc))
        slot.loaded = False
        metrics.MODEL_LOADED.labels(*_labels(slot)).set(0)

    def _load(self, slot: _Slot) -> None:
        log.info("Loading %s %s on %s (%d MB)", slot.kind, slot.entry.id, slot.device, slot.need_mb)
        started = self.clock()
        try:
            with tracing.span("model.load", model_id=slot.entry.id, device=slot.device):
                slot.adapter.load(slot.entry, slot.device, self.compute_type)
        except BaseException as exc:
            # A load that failed half way may hold memory the budget does not count. The
            # traceback's frames still reference the partial model: clear their locals
            # first, so the collection and the trim can free it.
            traceback.clear_frames(exc.__traceback__)
            self._unload(slot)
            memory.trim_process_memory()
            raise
        took = self.clock() - started
        # The cost a reload may have: the slowest load seen (a reload served from the
        # page cache is far quicker than one from disk).
        slot.load_secs = max(took, slot.load_secs or 0.0)
        slot.loaded = True
        self.stats.loads[slot.entry.id] += 1
        metrics.MODEL_LOADED.labels(*_labels(slot)).set(1)
        metrics.MODEL_LOAD_SECONDS.labels(*_labels(slot)).observe(took)
        log.info("Model %s loaded in %.1fs; %s", slot.entry.id, took, self)

    def _use(self, slot: _Slot) -> None:
        slot.credit = self._inflation + slot.cost()
        slot.last_used = self.clock()


@dataclass
class PooledAligner:
    """``Aligner`` of one job: each language's segments go to the plan's aligner for that
    language, loaded through the pool (so it counts in the budget and may stay loaded
    for the next job). ``preload`` loads it before the stage is timed when the job has
    one language; with several (a detected language), each loads when its segments come.

    Segments timed by their recogniser (``word_source`` ``native``) are passed through.
    A language without a model: its segments are passed through with ``skip_uncovered``
    (word timings preferred), else ``alignment_unavailable``."""

    pool: ModelPool
    models: dict[str, str]
    skip_uncovered: bool = False

    def info(self) -> AdapterInfo:
        return self.pool.adapter("aligner", next(iter(self.models.values()))).info()

    def preload(self) -> None:
        """Load the one language's aligner before the stage is timed. A failure is only
        logged: ``align`` loads again inside the stage, where a failed load is the
        stage's failure (skipped with a warning when alignment is preferred), as it is
        for a language detected during the job."""
        if len(set(self.models.values())) != 1:
            return
        model_id = next(iter(self.models.values()))
        try:
            self.pool.load("aligner", model_id)
        except Exception as exc:
            log.warning("Preloading aligner %s failed; the alignment stage tries again: %s", model_id, safe_error(exc))

    def align(
        self, audio: AudioRef, segments: Sequence[RecSegment], language: str, *, ctx: StageContext
    ) -> list[RecSegment]:
        if not segments or all(s.word_source == "native" for s in segments):
            return list(segments)
        model_id = self.models.get(language) or self.models.get(primary(language))
        if model_id is None:
            if self.skip_uncovered:
                return list(segments)
            raise PermanentStageError("alignment_unavailable", f"no aligner installed for {language}")
        ctx.check()
        self.pool.load("aligner", model_id)
        return self.pool.adapter("aligner", model_id).align(audio, segments, language, ctx=ctx)

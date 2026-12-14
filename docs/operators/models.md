# Models

No model weights ship with Specivo Speech. The service has a catalogue of models it can run,
each pinned to an exact revision with every file's size and sha256; the operator installs the
ones a deployment needs into one directory. The full catalogue, with every model's licence and
attribution, is
[`MODELS.md`](https://github.com/specivo/specivo-speech/blob/main/MODELS.md) in the repository.

## The models directory

All weights and every library cache live in one directory, `MODELS_DIR`:

| Where | `MODELS_DIR` |
|---|---|
| Containers | `/models`, a host directory mounted from `MODELS_HOST_DIR` (`./models` next to the compose file) |
| Native | `$XDG_DATA_HOME/specivo-speech/models`, else `~/.local/share/specivo-speech/models` |

- Only `specivo-speech models install` writes it. In compose that is the one-off `models`
  service (profile `tools`), the only service that mounts the directory writable.
- Workers (the inference daemons and the realtime worker) mount it read only and run with
  `MODELS_READ_ONLY=true`, the default. They never download; a model that is not installed fails
  the job with `model_not_installed`, naming the install command.
- The API and the media workers do not mount it.
- The directory, everything in it and every directory above it must belong to the service's
  account (uid 10005 in the images) or root, and must not be writable by group or others.
  Otherwise the processes refuse to start and name the paths. Fix it with:

    ```sh
    sudo chown -R 10005:10005 DIR   # or root:root for a directory the workers only read
    sudo chmod -R go-w DIR
    ```

  Why this check exists is on [Models and the overlay](../security/models.md).
- NLTK refuses data that an account other than the service's or root owns, or that group or
  others can write. If a worker reports that NLTK refuses `punkt_tab`, run `chmod -R go-w` on the
  models directory and check its owner.

Every library cache the workers use points into the directory: the inference daemon, the realtime
worker and `models` set `HF_HOME`, `HF_HUB_CACHE`, `TORCH_HOME`, `XDG_CACHE_HOME`, `NLTK_DATA` and
the like under `MODELS_DIR` before any model library loads, so nothing is written to `~/.cache`,
`~/nltk_data` or a container's writable layer. They also turn the libraries' telemetry off
(`PYANNOTE_METRICS_ENABLED=false`, `HF_HUB_DISABLE_TELEMETRY=1`) unless you set these yourself.

## Installing

```sh
specivo-speech models list                          # the catalogue, licences, what is installed
specivo-speech models list --kind recognizer --installed
specivo-speech models install whisper-small wav2vec2-base-960h-en
specivo-speech models install whisper-th-large-v3-combined --device cuda
specivo-speech models verify                        # hash the installed files again
```

In compose, prefix the commands with `docker compose run --rm models` instead of
`specivo-speech models`.

- `--device` chooses the quantization of a model that is converted to CTranslate2 on install
  (default: `DEVICE`).
- **Gated models** (`pyannote-community-1`, the diarizer) need their terms accepted on the model
  hub, `--accept-terms MODEL_ID`, and a hub token in `HF_TOKEN` for that one command. Workers need
  no token.
- **Licences.** Models whose weights are non-commercial (`CC-BY-NC*`) or have no clear licence
  install only with `--accept-licence MODEL_ID`, once you have checked that the licence allows
  your use. `models list` shows each model's licence and class. Since 0.3.0 a model whose
  weights state no licence we could verify is also marked `status: experimental`, which
  `GET /v1/models` shows; it still installs only with `--accept-licence`, and routing treats it
  as before. Today that is four aligners: `wav2vec2-xls-r-300m-ftspeech-da`,
  `wav2vec2-xls-r-300m-hebrew`, `wav2vec2-large-xlsr-hindi` and `wav2vec2-xls-r-parlaspeech-hr`.
  The Galician aligner (`wav2vec2-large-xlsr-galician`) is recorded as Apache-2.0 since 0.3.0
  and needs no `--accept-licence`. Where each licence comes from is in `MODELS.md`.
- An install is checked file by file against the pinned sha256, moved into place in one step,
  and recorded in `MODELS_DIR/<id>/installed.json`. `--force` installs again.
- `HF_ENDPOINT` points `models install` at a mirror of the model hub with the same URL layout. It
  must be `https` (plain `http` only for localhost).
- Installing an aligner also installs NLTK's `punkt_tab` sentence splitter into
  `MODELS_DIR/nltk_data`.
- `models verify` hashes every installed file again and exits non-zero on any problem.

### What `models list` shows

Each row has the model's id, kind, tier, size, the weights' licence (`not stated` when there is
none), its class `use` (`commercial`, `non_commercial`, `unknown`), its state and its languages.
`--json` gives the same rows, with the class as `licence_use`. A `*` after the state means the
image lacks the model's library, so the model cannot load here (for example Whisper on a `cpu`
image built with `CPU_ENGINE_EXTRA=gigaam`).

| State | Meaning | Fix |
|---|---|---|
| `installed` | Ready to load | |
| `missing` | Not installed | `models install MODEL_ID` |
| `stale` | Installed from other pinned files: the catalogue entry changed since | `models install MODEL_ID` |
| `broken` | A file is missing or has another size | `models install MODEL_ID` |
| `unaccepted` | The licence needs an opt-in that the install did not record | `models install --accept-licence MODEL_ID MODEL_ID`, or delete `MODELS_DIR/<id>/` |

`--installed` lists every model with files in the directory, in any state but `missing`. A model
that is not `installed` is not registered by the workers, so nothing is routed to it, and
`models verify` fails for it.

Recording a licence acceptance downloads nothing again: `models install --accept-licence ID ID` on
an `unaccepted` model only writes it into the manifest and prints `ID: accepted`. A later
`models install ID` of an accepted model answers `present`; `--force`, or a reinstall after the
pinned files changed, needs the flag again.

### What a deployment needs

| Stage | Needed | Example |
|---|---|---|
| Voice activity | Always | `silero-vad-v6` ships inside a library; nothing to install |
| Recognition | At least one recogniser for each language you serve | `whisper-small` (many languages), `gigaam-v4-ctc` (Russian), `whisper-th-large-v3-combined` (Thai) |
| Alignment | For word times with Whisper, one aligner per language | `wav2vec2-base-960h-en` |
| Diarization | For speakers | `pyannote-community-1` |
| Realtime | The models of `REALTIME_MODELS` (capability `recognize`) | `gigaam-v4-ctc` (the default), `whisper-base`, `whisper-small` |

Install the same models on every inference worker of a pool. Any of them may take any job of the pool,
so the API routes only to models that **every** live worker of the pool can load, and logs a warning
naming the ones that are missing somewhere. By default there is one pool, `inference`; workers with
different models (a GPU machine next to a CPU server) get
[a pool each](gpu-machine.md#a-pool-of-its-own). Workers register what they can load on their
heartbeat; `GET /v1/capabilities` and `GET /v1/admin/status` show it.

## Choosing models: routing rules

For each request the planner picks the recogniser by pins, language and tier, then the aligner
and diarizer ([Model routing](../architecture/model-routing.md)). A deployment can prefer its
own choices with `ROUTING_RULES` on the API, an ordered list where the first match wins:

```sh
ROUTING_RULES='[{language: th, tier: accurate, use: whisper-th-large-v3-combined}]'
```

A rule whose model is not available is passed over; a rule that names an unknown model, or a
model that is not a recogniser, stops the API at start.

## Adding or changing models: the overlay

`MODELS_OVERLAY_DIR` is a directory of YAML files in the catalogue's own format (a `models:`
list). For a shipped id, an overlay entry merges `capabilities`, `licence` and `options` key by
key and replaces any other key, for example to correct a memory estimate or to record a
commercial licence bought from a publisher. A new id adds a complete entry, for example a
fine-tune, which must pin its files with sizes and sha256 like every shipped entry.

Mount the overlay into the API, the workers and the `models` service alike. It is subject to the
same ownership check as the models directory. An invalid overlay or an id defined twice stops
the processes at start.

## Chunk length

The chunk planner cuts each file into chunks no longer than the recogniser's window: 30 s for
Whisper, 25 s for GigaAM. A catalogue entry's `max_chunk_ms` capability shortens it for one
model; it never lengthens the engine's window. The shipped catalogue uses this for
`whisper-th-large-v3-combined`, at 20 s (`max_chunk_ms: 20000`): when speech fills a whole 30 s
window to its end, that model drops or invents the last sentence, while two shorter chunks cut
at a pause decode it in full. A job with several recognisers cuts every chunk for the shortest
window among them. Chunks are cut before the language is identified, so a job with language
detection counts every recogniser it may route to: where Thai can be routed to
`whisper-th-large-v3-combined`, such a job gets 20 s chunks whatever language it turns out to be.

The multilingual Whisper models keep 30 s. On Thai speech that fills a whole window,
`whisper-base` and `whisper-small` lose the end the same way; on English recordings 20 s chunks
gave them no better transcripts, and cost `whisper-small` about a quarter more recognition time
(Whisper pads every chunk to 30 s). The window is one per model, not per language, so a
deployment that routes Thai to these models can shorten it in the overlay (at least 1000):

```yaml
models:
  - id: whisper-small
    capabilities:
      max_chunk_ms: 20000
```

`max_chunk_ms` applies to transcription jobs. The realtime worker cuts its own windows
(22 s by default) and does not read it.

The catalogue and the overlay are read at start: a changed `max_chunk_ms` applies after the
processes that read the catalogue (the API and the workers) restart.

## Devices

`DEVICE` (`cpu`, `cuda`, `mps`) and `COMPUTE_TYPE` choose where and how the inference daemon runs
its models; `DIARIZE_DEVICE` can put diarization on another device. A worker registers only the
models whose catalogue entry lists its device.

## Memory budget and warm models

From 0.2.0 an inference daemon keeps several models loaded at once, within a memory budget, so a
deployment that alternates between models does not load and unload one on every job.

- **What counts.** Each loaded model counts its catalogue `memory_mb` for the device it runs on:
  what it holds once loaded (weights and runtime). On top of that, a load leaves room for the
  decode working memory (`decode_mb`) of the running job: the largest one among the job's models,
  not the sum, because a job's stages run one after the other; models the job does not use do not
  add to it. Both are shown in `GET /v1/capabilities` (correct an estimate in the overlay, and
  restate both figures: an overlay's `devices` replaces the shipped list). Models on the CPU or
  Apple MPS count against `WORKER_MEMORY_BUDGET_MB`, models on a CUDA card against
  `WORKER_GPU_MEMORY_BUDGET_MB`. With `0`, the default, the budget is 75 % of the container's
  memory limit (or of the machine's memory) and 90 % of the card. The daemon logs the budget and
  where it came from at start. The budget counts the catalogue figures, not the process's
  measured memory: leave room for the process itself (about 1.5 GB: libraries, audio, buffers).
  A Whisper model's `decode_mb` is for a batch of 16 chunks and the pool scales it by
  `WHISPER_BATCH_SIZE` (about 0.5 GB per chunk for whisper-small); a CPU gains no speed from a
  large batch, so a small server sets 4.
- **Set the budgets yourself when processes share memory.** Each daemon derives its default on
  its own, so two daemons, or a daemon and the realtime worker, on one host or card can together
  exceed it. The container limit is read from the cgroup root (`/sys/fs/cgroup`); a native
  service limited by its service manager (a systemd `MemoryMax=`) is not seen, and the default
  then comes from the machine's memory. One GPU budget covers every CUDA card the daemon uses
  (`DEVICE` and `DIARIZE_DEVICE`), sized from the first card it reads.
- **When a model does not fit**, others are unloaded first: models the running job does not use
  before the ones it does, then the one least recently used, weighted by how long it took to load
  (a slow model stays longer).
- **Models that can never fit** (larger than the budget left beside the warm models) are not
  registered as loadable, so the planner does not route to them on that worker, and the worker
  logs a warning ([below](#an-installed-model-is-not-offered)). A load that
  could not fit even with every other model unloaded unloads nothing.
- **Aligners.** At most `ALIGNERS_KEPT` (2) aligners stay loaded, one per language. When a job's
  language is known, its aligner loads before the alignment stage is timed; if that load fails,
  the stage loads it again, so with `word_timings: preferred` the job still succeeds without word
  timings and with a warning.
- **Warm models.** `WARM_MODELS` are loaded at start, before the worker registers, and never
  unloaded. One that is unknown, cannot load on the worker (not installed, licence not accepted,
  not listed for its device) or is too large stops the daemon with exit code 2.
- **Idle unload.** When the worker finds no job, `MODEL_IDLE_UNLOAD_SECS` unloads each model
  (warm ones excepted) not used for that long; `0`, the default, keeps them loaded.
- After models are unloaded, and after every job, the worker collects garbage, frees the device
  caches and, on Linux with glibc, returns freed memory to the system (`malloc_trim`).

A worker also prefers jobs whose models it has loaded: see
[the queue](../architecture/queue.md#claim) (`CLAIM_AFFINITY_MAX_SKIP_SECS`).

### An installed model is not offered

A request answers `422 unsupported_language` ("No installed model covers this language") or
`model_unavailable`, and `models list` shows the model as installed. The usual cause is its size: an
inference worker leaves out a model that needs more than its memory budget, and to the API such a
model is not installed. Look in two places:

- the worker's log: one warning for each model it leaves out, at start or at the first heartbeat
  after the model was installed, such as `whisper-base is installed but does not fit this worker's
  memory budget`, with what the model needs, the budget and the settings that change them;
- `specivo-speech doctor --process daemon`, the check `model_budget`, which says the same.

Then change one of these:

| Setting | When |
|---|---|
| `WHISPER_BATCH_SIZE` | A Whisper model. Its decode memory follows the batch (default 16): on a CPU set `4`, which costs no speed |
| `GIGAAM_BATCH_SIZE` | A GigaAM model, with a batch above 4 |
| `WORKER_MEMORY_BUDGET_MB` | The CPU or Apple MPS. `0` is 75 % of the container's memory limit or of the machine's memory: raise the limit, or set the budget yourself |
| `WORKER_GPU_MEMORY_BUDGET_MB` | A CUDA card. `0` is 90 % of it |
| `WARM_MODELS` | The warning says that warm models hold a part of the budget, or need memory kept free to decode |

When neither place names the model, some live worker of the pool does not have it: install the same
models on every worker ([Models the API routes to](../architecture/model-routing.md#installed-and-available)).

### The catalogue's memory figures

The CPU figures are measured, by model class, on an arm64 CPU (int8 CTranslate2 for Whisper,
float32 torch for the rest) with real speech of 30 s up to 30 minutes, and carry a margin of about
10 %. A Linux amd64 image differs a little, and after each job it also returns freed memory to the
system, so its resident memory between jobs is lower. An overlay that corrects the figures of a model others copy (`measured_as`) and leaves out
`measured: true` turns those others into estimates (their `measured_as` is dropped); a
`measured_as` the overlay writes itself must name a model measured on that device. Each device of a model in
`GET /v1/capabilities` says where its figures come from: `measured` true for the model that was
measured, `measured_as` (added in 0.3.0) naming that model for the others of its class, neither
for an estimate. In MB on a CPU, loaded plus decode (Whisper's decode is for a batch of 16):

| Model class | Entries | Loaded | Decode |
|---|---|---|---|
| `whisper-base` | | 650 | 5000 |
| `whisper-small` | | 1150 | 8400 |
| `whisper-medium` | | 1950 | 8900 |
| `whisper-large-v3-turbo` | | 2050 | 8700 |
| `whisper-large-v3` | also `whisper-th-large-v3-combined` (same architecture) | 2900 | 10200 |
| `gigaam-v4-ctc` | | 1450 | 950 |
| `silero-vad-v6` | | 50 | 520 |
| `pyannote-community-1` | | 150 | 5200 |
| base wav2vec2 aligner (378 MB) | English and the VoxPopuli languages, Vietnamese | 1150 | 650 |
| large and XLS-R 300M aligners (1.26 GB) | most languages | 1850 | 900 |
| 1B aligners (3.85 GB) | the two Norwegian ones | 4600 | 900 |

Decode figures grow with the input and are for recordings of up to about 20 minutes. The voice
activity model's reaches a plateau within half an hour (520 MB). GigaAM's figure is for its
default batch of 4 (`GIGAAM_BATCH_SIZE`); the pool counts a larger batch in proportion (a batch
of 8: 1900 MB) and a smaller one as 4, because below 4 the recording's length, not the batch,
drives it. Measured (synthetic Russian speech, 20 minutes): about 850 MB at a batch of 1 to 4,
1.6 GB at 8, 2.0 GB at 16; a half-hour recording took up to 1.6 GB at a batch of 4. Pyannote's
grows slowly: 3.1 GB for 30 s, 4.3 GB for 10 minutes and 4.8 GB for 20 minutes of real speech;
on synthetic dialogue it grew 6 % from 20 to 40 minutes and 9 % from 20 to 60 minutes, which
uses up the figure's margin at an hour. For longer recordings with speakers, add room to the
budget. A recogniser's decode
figure includes the voice activity pass before it. How to measure a model of your own:
[Measuring a model's memory](../development/measuring-model-memory.md).

On a CUDA card the figures are measured on an NVIDIA H100 with float16 and a Whisper batch of 16,
with the same margin:

| Model class | Loaded | Decode |
|---|---|---|
| `whisper-base` | 950 | 750 |
| `whisper-small` | 1450 | 2550 |
| `whisper-medium` | 2850 | 4300 |
| `whisper-large-v3-turbo` | 3050 | 3550 |
| `whisper-large-v3` | 4850 | 7350 |
| `whisper-th-large-v3-combined` | 4850 | 7350 |
| `pyannote-community-1` | 2450 | 0 |
| base wav2vec2 aligner | 1150 | 0 |
| large and XLS-R 300M aligners | 2150 | 0 |

Whisper's decode memory also depends on the language: Thai needs more tokens than English for the
same speech, and large-v3 took about 1.8 GB more for it. The figures of large-v3 and the Thai model
are for Thai; base, small and medium were measured on English and carry a calculated allowance.

The aligners and pyannote keep their working memory on the card until they are unloaded, so it
counts as loaded. Their figures leave out the CUDA context, which a Whisper model on the same card
already counts: add about 0.5 GB when none shares it. GigaAM (2000), the voice activity model (50) and the 1B aligners (5000) are
estimates on CUDA. [The GPU machine](gpu-machine.md#memory-on-the-gpu-machine) says what fits which
card.

A job whose language is detected may need several recognisers (each detected language is routed
to its own, for example Thai to `whisper-th-large-v3-combined` when it is installed). They load
one after the other through the same budget, so a worker whose budget fits one recogniser still
runs the job, unloading the first to load the second.

## Languages

Added in 0.2.0. Which languages a deployment covers follows from the models installed: each
language needs a recogniser; word timings need an aligner for it (or a recogniser that times
words itself); detection needs a recogniser that detects the language (Whisper). The table for
the whole built-in catalogue is [Language coverage](language-coverage.md) (generated from the
catalogue, `make coverage-doc`); what this deployment covers is `languages` in
`GET /v1/capabilities`. The thresholds of detection are the `LANGUAGE_*` settings
([Settings](settings.md)).

## What's next

- [Model routing](../architecture/model-routing.md): how the planner chooses.
- [Language coverage](language-coverage.md): which stage covers which language.
- [Models and the overlay](../security/models.md): the security model behind these rules.

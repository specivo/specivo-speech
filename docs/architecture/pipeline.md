# The stage pipeline

A transcription is not one call into one engine. It is a sequence of stages, each served by its
own model through an adapter, with a checkpoint after each one. This lets a recogniser without
word timings be paired with an aligner, adds speakers to any recogniser, and lets a long file
resume after the stage that finished instead of starting over.

## Stages

| # | Stage | Where | Kind | Runs |
|---|---|---|---|---|
| 1 | `prepare` | Media worker | Core: probe, decode to 16 kHz mono FLAC | Always, once per upload |
| 2 | `vad` | Inference worker | Adapter: voice activity detection (Silero VAD), then the chunk planner | Always |
| 3 | `language_id` | Inference worker | Adapter: language identification (Whisper's language head), then the language decision | Skipped when the language is given |
| 4 | `recognition` | Inference worker | Adapter: Whisper (faster-whisper) or GigaAM, one recogniser per language | Always |
| 5 | `alignment` | Inference worker | Adapter: wav2vec2 forced alignment, one model per language | When the recogniser gives no word timings and `word_timings` is not `off` |
| 6 | `diarization` | Inference worker | Adapter: pyannote | When asked for |
| 7 | `punctuation` | Inference worker | Done by the recogniser in this release | Recorded, never run on its own |
| 8 | assemble | Inference worker | Core: speakers onto words, segmentation, the transcript document | Always |

```mermaid
flowchart LR
  P["prepare<br/>(media pool)"] --> V["vad<br/>+ chunk planner"]
  V --> L["language_id<br/>+ language decision"]
  L --> R["recognition"]
  R --> AL["alignment"]
  AL --> D["diarization"]
  D --> PU["punctuation<br/>(in recognition)"]
  PU --> AS["assemble<br/>transcript"]
  P -. "derived file:<br/>recognition audio" .-> BS[("Blob store")]
  V -. checkpoint .-> BS
  L -. checkpoint .-> BS
  R -. checkpoint .-> BS
  AL -. checkpoint .-> BS
  D -. checkpoint .-> BS
  AS -. "transcript .json.zst" .-> BS
```

The recognition copy has the recording's own timeline: gaps in its timestamps are silence, and so is
the time before audio that starts after the picture, so the
transcript's times are those of a player and of an [edit](../integrators/edits.md#the-files-timeline).

The `prepare` output, the recognition copy, is itself the checkpoint of that stage: it is a
file of its own that later jobs on the same upload reuse. The inference stages write their
checkpoints to `t/<tenant>/work/<job_id>/<stage>.json`.

## How the runner runs a stage

The runner (`pipeline/runner.py`) goes through the planned stages in order. For each one it
does exactly one of these:

1. **Not run.** The plan says why: `skipped` (`not_requested`, `not_needed`, `unavailable`), or
   `ok` with reason `in_recognition` when the recogniser did the work itself (Whisper
   punctuates; GigaAM gives word timings; a job planned before 0.2.0 with `language: auto`
   detects inside the recogniser).
2. **Restored.** An earlier attempt of the same job finished this stage, its record carries the
   same key (checkpoint schema, models, adapters, routes, options), and the checkpoint reads
   back. The output is restored, the event is `stage_restored`, and the stage does not run.
3. **Run.** A safe point (the job stops here if it was cancelled, lost its lease, or the worker
   is shutting down), then the model is loaded, then the stage runs. A recognition with several
   recognisers (one per language) loads each one when its chunks come, so they take turns in
   memory. A transient error is
   tried in place up to 3 times in all (2 retries) with backoff and jitter, honouring a `Retry-After`; running
   out of device memory halves the batch in use first (down to 1; a recogniser never decodes more
   at once than its batch setting, for Whisper the batch the model pool reserves memory for). Recognition retries only the chunks still
   missing. The output is written as a checkpoint, then the stage is recorded `ok`.
4. **Failed.** The stage is recorded `failed`. A `required` stage fails the job with its code. A
   `preferred` stage adds a warning and the job goes on without its output, unless the failure
   was transient and the job has attempts left: then the job is retried as a whole, with every
   stage before this one restored from its checkpoint.

```mermaid
flowchart TD
  S["Next planned stage"] --> N{"Planned to run?"}
  N -- no --> NR["Record skipped,<br/>or ok / in_recognition"]
  N -- yes --> C{"Checkpoint of an earlier<br/>attempt with the same key?"}
  C -- yes --> RS["Restore output<br/>stage_restored"]
  C -- no --> SP["Safe point:<br/>cancel, lease, shutdown"]
  SP --> LD["Load models"]
  LD --> RUN["Run the stage"]
  RUN -- "transient error,<br/>tries left" --> RUN
  RUN -- ok --> CK["Write checkpoint<br/>record ok"]
  RUN -- "failed" --> F{"required?"}
  F -- yes --> JF["Job fails with the stage's code"]
  F -- "no (preferred)" --> W["Record failed, add a warning,<br/>go on"]
  NR --> S
  RS --> S
  CK --> S
  W --> S
```

Checkpoints survive the job's own retries, hand-backs and lease recovery, and are deleted when
the job ends. A retry requested through the API (`POST /v1/jobs/{id}/retry`) clears the stage
records and starts from the first stage.

Stage records are on the job (`stages` in `GET /v1/jobs/{id}`, with status, model, tries,
duration and whether the output was restored), and progress is weighted, with recognition
counting for most of it.

## Required or preferred

Two request fields decide whether a missing stage fails the job:

| Field | Values | Meaning |
|---|---|---|
| `word_timings` | `required`, `preferred` (default), `off` | `required`: no aligner for the language, or an alignment failure, fails the job. `preferred`: the transcript says why the words have no times |
| `diarization` | `required`, `preferred` (default), `off` | The same rule for speakers |

A job that finishes with a skipped or failed preferred stage is `succeeded` with a non-empty
`warnings` list (`alignment_unavailable`, `alignment_failed`, `diarization_unavailable`,
`diarization_failed`, `word_timings_unavailable`). In a job of several languages, a language
without an aligner leaves only its own segments without word timings, with
`word_timings_unavailable` naming the language and the number of its segments. Nothing is dropped silently. Diarization
needs a pyannote model installed on the workers; without one, `required` is refused at submit.

## Long files: the chunk planner

Recognisers take a limited window (30 s for Whisper, 25 s for GigaAM). A model's catalogue entry
can ask for shorter chunks with its `max_chunk_ms` capability; it never lengthens the engine's
window. `whisper-th-large-v3-combined` asks for 20 s: when speech fills a whole 30 s window to
its end, it drops or invents the last sentence. One planner in the core cuts every file the same
way, whatever the engine:

1. `vad` gives the speech regions. It scores the audio in blocks, so memory stays flat on long
   files and a stop request is seen between blocks.
2. The chunk planner joins regions into chunks no longer than the recogniser's window. A chunk
   boundary is placed in a pause between regions.
3. A region longer than the window with no pause is cut at its quietest point; the chunk is
   marked as a forced cut. No chunk is ever longer than the window.
4. The recogniser batches the chunks sorted by length, which keeps padding small, then the
   results are put back in time order.
5. Diarization runs on the whole file, not per chunk, so speakers stay consistent across the
   recording.

With several recognisers in one job (detected languages routed to different models) every chunk
is cut for the shortest window among them. With `code_switching: segments` pieces of speech are
joined only up to 10 s, so a change of language falls between two chunks more often.

## Languages

Added in 0.2.0. When the language is not given (`language: auto`, a candidate list `language_candidates`,
or `code_switching: segments`), the `language_id` stage identifies it after `vad`:

- **Whole file:** the longest chunk of each third of the voiced time is identified; the highest
  summed confidence wins and every chunk is routed to it.
- **Per chunk** (`code_switching: segments`): every chunk is identified, then smoothed (short or
  unsure chunks take their neighbour's language, a lone chunk between two runs of another
  language needs length and confidence, at most `MAX_LANGUAGES` languages).

The stage's checkpoint is the identifier's raw answers; the decision (`pipeline/languages.py`)
runs after it, also after a restore, and sets each chunk's language. Recognition then sends each
chunk to the recogniser the plan routed for its language, one recogniser after the other;
alignment groups the segments by language and aligns each language with its own model. Details
for clients: [Languages](../integrators/languages.md).

Chunks never overlap and every cut is in a pause or at an energy minimum, so there is no
overlap-and-deduplicate stitching at the seams.

**Assemble** then gives each word the speaker whose turn overlaps it, splits segments where the
speaker changes and at sentence ends, joins a sentence that runs across a chunk edge (same
speaker and language, gap up to 3 s), and caps a segment at 30 s. The result is the
[transcript document](../integrators/transcript-format.md).

## Adapters

Every engine is a stage adapter in `engines/`, one per module:

| Adapter | Stage | Library |
|---|---|---|
| `silero` | `vad` | Silero VAD v6 (the ONNX file inside the faster-whisper wheel; nothing is downloaded) |
| `whisper` | `recognition` | faster-whisper through WhisperX's batched generation |
| `gigaam_asr` | `recognition` | GigaAM v4 CTC, with native word timings |
| `align` | `alignment` | wav2vec2 forced alignment (WhisperX), loaded per language |
| `diarize` | `diarization` | pyannote `speaker-diarization-community-1` |

Adapters implement the protocols in `stages/protocols.py` and exchange only the types in
`stages/types.py`, with every time an integer number of milliseconds on the prepared audio. An
adapter imports its library only when it loads, checks for a stop between batches, raises a
transient, resource or permanent error, and never touches the database, downloads anything or
logs text. The model pool (`engines/pool.py`) makes one adapter per catalogue entry, loads it
when a job needs it and keeps it loaded after the job, within the worker's memory budget: a model
that does not fit unloads others first (those the running job does not use, then the least
recently used weighted by load time), at most `ALIGNERS_KEPT` aligners stay loaded, and
`WARM_MODELS` are loaded at start and pinned. See
[Memory budget and warm models](../operators/models.md#memory-budget-and-warm-models).

The inference worker reads the prepared FLAC with soundfile after checking its header (FLAC,
16-bit, 16 kHz, mono); it never starts ffmpeg.

## What is not built yet

Not part of the current release: a language identification model of its own (kind
`language_id`; Whisper's language head serves today), a separate punctuation model, and partial
transcripts of a running job.

## What's next

- [Model routing](model-routing.md): how each stage's model is chosen at submit.
- [Transcript format](../integrators/transcript-format.md): what assemble writes.

# Model routing

Which model runs each stage of a job is decided once, when the job is submitted, from three
inputs: the model catalogue, the models the running workers have installed, and the request.
The decision is stored on the job as its plan, and the worker runs the plan as it is.

```mermaid
flowchart LR
  subgraph Catalogue["Catalogue: what exists"]
    Y["Built-in YAML<br/>registry/models/*.yaml"]
    O["Deployment overlay<br/>MODELS_OVERLAY_DIR"]
  end
  subgraph Installed["Installed: what can load"]
    MD[("MODELS_DIR<br/>installed.json per model")]
    W["workers table:<br/>each inference worker's pool<br/>and loadable models"]
  end
  Y --> CAT["Merged catalogue"]
  O --> CAT
  MD --> W
  CAT --> AV["Available, per pool =<br/>models every live worker<br/>of the pool can load"]
  W --> AV
  RQ["Request:<br/>language, tier, pins,<br/>word_timings, diarization"] --> PL["Planner<br/>pipeline/planner.py"]
  AV --> PL
  RR["ROUTING_RULES"] --> PL
  IP["INFERENCE_POOLS"] --> PL
  PL -- "the pool and a model per stage" --> PLAN["jobs.plan<br/>run as stored"]
  PL -- "cannot run" --> X["422 at submit"]
  AV --> CAP["GET /v1/capabilities<br/>GET /v1/models"]
```

## The catalogue

Every model is an entry in the catalogue: YAML files inside the package, one per model family,
plus an optional overlay directory of the deployment (`MODELS_OVERLAY_DIR`). An entry names:

- its `id`, which carries the model's version: new weights mean a new id, never an alias;
- its `kind`, the stage it serves: `recognizer`, `aligner`, `diarizer`, `vad`;
- its `adapter`, and the `languages` it covers, always listed (never a wildcard);
- its `tier` (`fast`, `balanced`, `accurate`) and capabilities (word timings, punctuation,
  language detection, window length (`max_chunk_ms`, which can only shorten the engine's
  window), use on the realtime path);
- the devices it runs on, with the memory it holds loaded (`memory_mb`) and the working memory a
  running job needs on top (`decode_mb`), and where those figures come from: `measured: true`
  when this model was measured on that device, `measured_as: <id>` (added in 0.3.0) when they
  copy the measurement of another model of the same architecture and size, neither for an
  estimate (every CUDA figure today). GigaAM's `decode_mb` is for a batch of 4 and a daemon
  scales it with a larger `GIGAAM_BATCH_SIZE`;
- its licence (code, weights, attribution), the licence class `use`, and its `status`
  (`experimental` since 0.3.0 for a model whose weights state no licence we could verify);
- its artifacts, pinned to a model hub commit or to URLs, with every file's size and sha256.

The shipped catalogue has seven recognisers (`whisper-base`, `whisper-small`,
`whisper-medium`, `whisper-large-v3-turbo`, `whisper-large-v3`, `whisper-th-large-v3-combined`
and `gigaam-v4-ctc`), 41 aligners of one language each, `pyannote-community-1` for diarization
and `silero-vad-v6`. `specivo-speech models list` shows them, with their licences, and the
repository's `MODELS.md` has every model's licence and attribution.

The overlay uses the same format. For a shipped id it merges `capabilities`, `licence` and
`options` key by key and replaces any other key; a new id adds a complete entry. An invalid
catalogue or overlay, or an id defined twice, stops the process at start. How the overlay is
protected is on [Models and the overlay](../security/models.md).

## Installed and available

`specivo-speech models install` downloads a model into `MODELS_DIR/<id>/`, checks every file's
sha256, converts it to CTranslate2 when the catalogue says so, and writes a manifest
(`installed.json`). Workers never download: they load only installed models, from a read-only
mount.

Each inference worker registers in the `workers` table the models it can load: installed,
licence accepted when the licence asks for it, adapter importable, and listed for the device the
model's kind loads on, and small enough for its memory budget beside its warm models (`memory_mb` plus `decode_mb`). It
refreshes this on its heartbeat.

**Available means every live worker of the pool has it.** Any worker of a pool may claim any
job of the pool, so a model that only some of them have is not routed to; the API logs a warning
that names the models only some workers have. A worker counts as live when it was heard from in the last
300 seconds. The rule for operators follows: install the same models on every inference worker of a
pool. A deployment has one inference pool, `inference`, unless `INFERENCE_POOLS` names others
([Pools](#pools)).

## The planner

`pipeline/planner.py` applies these rules in order:

1. **Pins.** A model pinned in the request (`models.recognition`, `models.alignment`,
   `models.diarization`) that is unknown or not available is `model_unavailable`; one that does
   not cover the language is `unsupported_language`. A pinned model is never substituted.
2. **Language.** Keep the recognisers that list the language. When the language is detected
   (`language=auto`, `language_candidates`, `code_switching=segments`; added in 0.2.0), the detector is a
   recogniser that detects the language and covers every candidate, chosen by the rules below;
   then each language it may answer with (the candidates, or all of its languages) is routed on
   its own by the same rules, and the languages whose recogniser is another model are listed in
   the plan's `stages.recognition.models`. One candidate is that language, without detection.
   None that covers the language: `unsupported_language`. None that detects: `auto` on a
   deployment with one installed language runs that language; otherwise a plain `auto` is
   `unsupported_language` with `details.reason: detection_unavailable` (as in 0.1.0), and a
   request with `language_candidates` or `code_switching` is `language_detection_unavailable`.
3. **Deployment rules.** `ROUTING_RULES`, an ordered list on the API, first match wins, for
   example `[{language: th, tier: accurate, use: whisper-th-large-v3-combined}]`. This is how a
   deployment prefers its fine-tune. A rule whose model is not available is passed over. A rule
   that names an unknown model, or a model that is not a recogniser, stops the API at start.
4. **Built-in order** for what is left: the requested tier (default `balanced`; when no model of
   that tier is available, the nearest, and the more accurate one wins a tie), then a model of
   one language before a multilingual one, then the least memory, then the id.
5. **Aligner** for each language the job may run in, only for the languages whose recogniser
   gives no word timings itself, and only when `word_timings` is not `off`. With detection, every
   language it may find gets its aligner; `word_timings=required` is refused unless all of them
   are covered. With `preferred`, a language without an aligner keeps its segments without word
   timings (`word_timings_unavailable`).
6. **Diarizer:** the pinned one, else the first available. `diarization=required` with none
   available is `diarization_unavailable`; `preferred` makes the stage `unavailable` and the job
   ends with a warning.
7. **Voice activity:** the available `vad` model.

With several inference pools these rules run once for each ([Pools](#pools)).

Every choice keeps its reason (`pin`, `deployment[0]`, `tier`, ...) in the plan, which
`GET /v1/jobs/{id}` shows, and the transcript's `stages` record which model ran.

### Pools

Added in 0.4.0. `INFERENCE_POOLS` on the API names the inference pools in order of preference, for
example `gpu:on_demand,cpu`; the daemons claim from them (`WORKER_POOLS=gpu`, `WORKER_POOLS=cpu`).
One worker runs every stage of a job, so `pipeline/pool_choice.py` plans the request for each pool
on that pool's models alone. Among the pools that can run it, the best match wins:

1. a pinned recogniser, or the first deployment rule that applies (a lower rule number wins);
2. the nearest tier of the recogniser (the more accurate one on a tie);
3. a local recogniser before a remote one;
4. the pool where fewer `preferred` stages (word timings, diarization) are unavailable;
5. the order of `INFERENCE_POOLS`.

A pool without what the request **requires** (the aligner for `word_timings=required`, a diarizer
for `diarization=required`) cannot run it. A stage that is only `preferred` decides between pools
that are equal up to there, never against the tier; where it is missing the stage is `unavailable`,
as in one pool. With detection, the recogniser that detects the language counts, not those
of the single languages. A pool that has one language and no detector takes a plain `auto` only when
no other pool, running or away, has another language.

The models of a pool:

| Live workers | Pool | Models |
|---|---|---|
| At least one | any | Those every live worker of the pool has |
| None | `name` | None: the pool is away. It is never chosen, and `GET /v1/capabilities` does not show it |
| None | `name:on_demand` | Those its last worker registered, however long ago; the job waits for the machine. A pool that never had a worker is passed over |

The last worker of a pool is the newest one that served this inference pool alone; only when there is
none, the newest that served it among others. So a worker that helps out with another pool's jobs does
not stand for that pool.

A pool that is away is expected back. A request that another pool can run goes there. One that no
running pool can run, but the away pool could with the models of its last worker, gets 503
`not_ready` (retry later), not a 422. Remove a pool that is gone for good from `INFERENCE_POOLS`.

The chosen pool is stored as the plan's `pool` (`plan.pool` of `GET /v1/jobs/{id}`). The media worker
hands the job over to it, admission counts the job's audio against its ceiling, and retries stay in
it; a plan without one means `inference`. A job is never moved to another pool by itself: work for a
pool whose workers do not come back waits until another worker claims from that pool too
([A GPU machine](../operators/gpu-machine.md#a-pool-of-its-own)).

When no pool can run a request, the refusal is the one that the models of all pools together would give.
If together they would do (the recogniser is in one pool, the required aligner in another), it is
that of the pool that lacks the least (an aligner or a diarizer rather than the recogniser or the
language), with `details.reason: no_single_pool`.

### Refusals at submit

| Status | Code | When |
|---|---|---|
| 422 | `unsupported_language` | No available recogniser covers the language or a candidate, or a pinned one does not |
| 422 | `language_detection_unavailable` | `language_candidates` or `code_switching: segments` and no available recogniser detects the language (among the candidates). Added in 0.2.0 |
| 422 | `model_unavailable` | A pinned model is unknown or not available in any pool, or the models are in different pools (`details.reason: no_single_pool`, also with the other codes) |
| 422 | `alignment_unavailable` | `word_timings=required` and no aligner covers the language |
| 422 | `diarization_unavailable` | `diarization=required` and no diarizer is available |
| 503 | `not_ready` | No inference worker is live, and no pool on demand had one; or only a pool that is away could run the request |

## Capabilities

`GET /v1/capabilities` answers from the same snapshot the planner uses: the available models,
the languages with the recognisers and aligners that cover each, whether detection can answer
with each, and its `word_unit` (the coverage table, `registry/coverage.py`; the same table for
the built-in catalogue is [Language coverage](../operators/language-coverage.md)), whether diarization is
available, the pools with their live workers (`available: on_demand` for one without any whose last
worker's models are known), and the upload limits. A client can see before
submitting that a language has no aligner on this deployment. `GET /v1/models` lists the
available models with their full entries, licences included, and the `pools` that can run each.

## What is not built yet

Not part of the current release: fallbacks to another model after a stage fails, and per-language
pins (`models.recognition` as a map).

## What's next

- [Models](../operators/models.md): installing models and writing routing rules.
- [Models and the overlay](../security/models.md): why the models directory and the overlay
  must belong to the operator.

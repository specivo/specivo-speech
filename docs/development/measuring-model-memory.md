# Measuring a model's memory

Every catalogue entry states, per device, two figures that the model pool uses
(see [Memory budget and warm models](../operators/models.md#memory-budget-and-warm-models)):

- `memory_mb`: what the model holds once it is loaded and has run once (weights and runtime,
  resident). Every loaded model counts it.
- `decode_mb`: the working memory a running job needs on top of that (activations, decoder
  caches, audio buffers). The pool reserves the largest one among the running job's models,
  never the sum: the stages of a job run one after the other.

Measure both with `scripts/measure_model_memory.py`, once per model class and device (models of
one architecture and size share their figures: every wav2vec2 large aligner, for example). Mark
where the figures come from, per device:

- `measured: true` on the model you measured on that device;
- `measured_as: <id>` on the other models of its class, naming the model you measured (the
  catalogue refuses an id that is not another entry measured on the same device);
- neither for an estimate (the CUDA figures today).

`GET /v1/capabilities` shows both fields for every device of a model.

## Method

1. Install the model into a scratch models directory (`MODELS_DIR`) with
   `specivo-speech models install`.
2. Run the script. It loads the model through the real pool and adapter, decodes real speech,
   and prints a JSON report. Run it under `test-lock` (or alone on the machine): a large model
   is a heavy run, and the figures are the process's resident memory, so a busy machine can swap.

```bash
MODELS_DIR=/scratch/models python scripts/measure_model_memory.py whisper-small \
    --audio speech.flac --language en --seconds 30 300 600
MODELS_DIR=/scratch/models python scripts/measure_model_memory.py wav2vec2-base-960h-en \
    --audio speech.flac --text-file speech.txt --language en --warm-up 5 --seconds 30 300
```

The report has `baseline_mb` (the process after importing the libraries the adapter uses),
`after_load_mb` (the growth over the baseline once the model is loaded) and, for each input
length, `peak_mb` and `decode_mb` (the growth of the highest resident memory seen while decoding
over the loaded model). The catalogue's `memory_mb` is `after_load_mb` plus a margin of about
10 %; `decode_mb` is the largest `decode_mb` of the report plus the same margin.

## What to watch for

- **Use real speech** with pauses, at least as long as the longest input you want to cover.
  Run the lengths shortest first: memory the allocator keeps after a long input would show in a
  later short one.
- **Batch size.** A Whisper recogniser decodes `WHISPER_BATCH_SIZE` chunks (30 s each) at
  once, and its decode memory grows with the number of chunks in the batch until the batch is
  full. Measure an input long enough to fill it (16 chunks is 8 minutes of speech), and state the
  figure for the default batch size; the operator docs give the figure per chunk. GigaAM's figure
  is for its default batch of 4 (`GIGAAM_BATCH_SIZE`): set the variable for the run, and measure
  1, 4 and 8 when the figure changes. Below 4 its decode memory follows the recording's length,
  not the batch; the pool scales the figure only for a larger batch.
- **Threads.** The script applies `TORCH_NUM_THREADS` before the model loads, as the daemon does,
  and the report states it with both batch sizes.
- **Memory-mapped weights.** A torch model loaded from safetensors (the aligners, pyannote)
  has few resident pages until it first runs. `--warm-up SECS` decodes that much audio before the
  load figure is taken, so the weights count. Do not use it for pyannote, where the warm-up's
  own activations would be counted as the model: its weights are small, and the rest is
  `decode_mb`.
- **The platform.** The figures in the catalogue come from an arm64 laptop CPU with int8
  CTranslate2. A Linux amd64 image differs a little (another allocator and kernels); on Linux the
  worker also returns freed memory after each job (`malloc_trim`), so the resident memory between
  jobs is lower than on macOS.
- **CUDA.** The script reads the process's resident memory, which does not show a card's memory:
  it measures the CPU. The CUDA figures of the catalogue are estimates (not marked `measured`)
  until someone reads them from the card (`nvidia-smi`, or `torch.cuda.max_memory_allocated`)
  with the same two steps, loaded and decoding.

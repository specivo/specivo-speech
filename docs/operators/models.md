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
  your use. `models list` shows each model's licence and class.
- An install is checked file by file against the pinned sha256, moved into place in one step,
  and recorded in `MODELS_DIR/<id>/installed.json`. `--force` installs again.

### What a deployment needs

| Stage | Needed | Example |
|---|---|---|
| Voice activity | Always | `silero-vad-v6` ships inside a library; nothing to install |
| Recognition | At least one recogniser for each language you serve | `whisper-small` (many languages), `gigaam-v4-ctc` (Russian), `whisper-th-large-v3-combined` (Thai) |
| Alignment | For word times with Whisper, one aligner per language | `wav2vec2-base-960h-en` |
| Diarization | For speakers | `pyannote-community-1` |
| Realtime | The model of `REALTIME_MODEL` | `gigaam-v4-ctc` (the default) |

Install the same models on every inference worker. Any inference worker may take any job, so
the API routes only to models that **every** live inference worker can load, and logs a warning
naming the ones that are missing somewhere. Workers register what they can load on their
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

## Devices

`DEVICE` (`cpu`, `cuda`, `mps`) and `COMPUTE_TYPE` choose where and how the inference daemon runs
its models; `DIARIZE_DEVICE` can put diarization on another device. A worker registers only the
models whose catalogue entry lists its device. `MODEL_IDLE_UNLOAD_SECS` unloads models after a
worker has been idle that long (0, the default, keeps them loaded).

## What's next

- [Model routing](../architecture/model-routing.md): how the planner chooses.
- [Models and the overlay](../security/models.md): the security model behind these rules.

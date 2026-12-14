# Models

Specivo Speech ships no model weights. Its catalogue (`src/specivo_speech/registry/models/*.yaml`)
lists the models it can run, each pinned to a commit of its hub repository (or to fixed URLs) with
the size and sha256 of every file. An operator installs the ones a deployment needs; the weights are
downloaded from their publishers then, under the publishers' licences, which this file names.

## Licences: non-commercial and unknown models are opt-in

Every entry states the licence of its weights (`licence.weights`, an SPDX id, or none when the
publisher states none) and its use class (`licence.use`):

- `commercial`: the licence allows commercial use (MIT, Apache-2.0, BSD, CC0-1.0, CC-BY, CC-BY-SA);
- `non_commercial`: it does not (CC-BY-NC-*);
- `unknown`: no licence is stated, or it is not one of the above.

The class is derived from the licence id (SPDX ids, case-insensitive). The shipped entries never
set `use` themselves; a deployment overlay sets it where the id alone does not tell (for example a
commercial licence bought from the publisher), and an overlay that changes `weights` without `use`
gets the class of the new id. A model shipped inside a Python package (`silero-vad-v6`) cannot
have an opt-in class: there is no install to record the acceptance, so the catalogue refuses it.

`specivo-speech models install` refuses `non_commercial` and `unknown` models unless you accept the
licence for that model: `--accept-licence MODEL_ID`, repeated per model. Read the licence first;
accept it only when it allows your use. The model's manifest (`installed.json`) records the
acceptance (model id, licence id and class); once installed, the model is routed like any other
(an aligner is then chosen automatically for its language). A later `models install` of it
without the flag reports it `present`; `--force` (a reinstall) needs the flag again. An
`--accept-licence` for a model that is not being installed is ignored with a warning.

```sh
specivo-speech models install voxpopuli-base-10k-fr --accept-licence voxpopuli-base-10k-fr
```

A model of this kind installed without the acceptance (before this rule, or after its catalogue
licence changed) shows the state `unaccepted` in `models list` (also with `--installed`), fails
`models verify`, and is not loaded or routed. Run the install command above to record the acceptance (nothing is downloaded
again), or delete `MODELS_DIR/<id>/` to drop the model.

`models list` shows each catalogue model's licence and class; `GET /v1/models` and
`GET /v1/capabilities` show them for the models the workers have (`licence.weights`, `licence.use`).

## Installing

```sh
specivo-speech models list                         # the catalogue, the licences, what is installed here
specivo-speech models install whisper-small silero-vad-v6 wav2vec2-base-960h-en
specivo-speech models install whisper-th-large-v3-combined --device cuda   # converted on install
HF_TOKEN=... specivo-speech models install pyannote-community-1 --accept-terms pyannote-community-1
specivo-speech models verify                       # re-hash what is installed
```

In compose: `docker compose run --rm models install ...` (the `models` service, profile `tools`,
the only one that writes the models directory). Workers mount the directory read-only
(`MODELS_READ_ONLY=true`, the default), never download, and register the models they can load;
`GET /v1/capabilities` shows them. Install the same models on every inference worker of a pool: any of
them may take a job, so only the models all of them have are routed to (the API logs the others).
A transcription that no installed model can serve is refused when it is submitted.

`whisper-th-large-v3-combined` is a Transformers checkpoint: `models install` converts it to
CTranslate2 (int8 for CPU, float16 for CUDA; give `--device` of the workers that run it). The
conversion needs about 4 GB of memory beyond the download (3.2 GB); the model needs about 12 GB of
GPU memory while it decodes, with the default batch. Its chunks are at most 20 s (`max_chunk_ms: 20000`), not
Whisper's full 30 s window: when speech fills a whole window to its end, this model drops or
invents the last sentence.

## Routing

Without a pin, the planner picks the recogniser: the deployment's rules first (`ROUTING_RULES` on
the API, a YAML list, first match wins), then the installed models of the requested tier (`fast`,
`balanced`, `accurate`; else the nearest), a model of one language before a multilingual one, the
least memory. For Thai at the accurate tier, with the Thai aligner for word timings:

```sh
specivo-speech models install whisper-th-large-v3-combined wav2vec2-large-xlsr-53-th
ROUTING_RULES='[{language: th, tier: accurate, use: whisper-th-large-v3-combined}]'
```

A rule whose model no running worker has is passed over. Pins (`models.recognition`,
`models.alignment`, `models.diarization` in a request) are used as given or refused.

## Catalogue

### Recognisers

| Id | Languages | Tier | Size | Memory (loaded + decode) | Weights licence | Use |
|---|---|---|---|---|---|---|
| `gigaam-v4-ctc` | ru | balanced | 472 MB | cuda 2.0 GB, cpu 1.45 GB + 0.95 GB decode (measured) | MIT | commercial |
| `whisper-th-large-v3-combined` | th | accurate | 3.22 GB | cuda 4.85 GB + 7.35 GB decode (measured), cpu 2.9 GB + 10.2 GB decode (measured as large-v3) | Apache-2.0 | commercial |
| `whisper-base` | 99 languages | fast | 148 MB | cuda 0.95 GB + 0.75 GB decode (measured), cpu 0.65 GB + 5.0 GB decode (measured) | MIT | commercial |
| `whisper-small` | 99 languages | fast | 486 MB | cuda 1.45 GB + 2.55 GB decode (measured), cpu 1.15 GB + 8.4 GB decode (measured) | MIT | commercial |
| `whisper-medium` | 99 languages | balanced | 1.53 GB | cuda 2.85 GB + 4.3 GB decode (measured), cpu 1.95 GB + 8.9 GB decode (measured) | MIT | commercial |
| `whisper-large-v3-turbo` | 100 languages | balanced | 1.62 GB | cuda 3.05 GB + 3.55 GB decode (measured), cpu 2.05 GB + 8.7 GB decode (measured) | MIT | commercial |
| `whisper-large-v3` | 100 languages | accurate | 3.09 GB | cuda 4.85 GB + 7.35 GB decode (measured), cpu 2.9 GB + 10.2 GB decode (measured) | MIT | commercial |

### Voice activity

| Id | Languages | Tier | Size | Memory (loaded + decode) | Weights licence | Use |
|---|---|---|---|---|---|---|
| `silero-vad-v6` | - | - | in the faster-whisper wheel | cpu 0.05 GB + 0.52 GB decode (measured), cuda 0.05 GB | MIT | commercial |

### Speaker separation

| Id | Languages | Tier | Size | Memory (loaded + decode) | Weights licence | Use |
|---|---|---|---|---|---|---|
| `pyannote-community-1` | - | - | 33 MB | cuda 2.45 GB (measured), cpu 0.15 GB + 5.2 GB decode (measured) | CC-BY-4.0 | commercial |

### Aligners (word timings)

| Id | Language | Size | Weights licence | Use | Source |
|---|---|---|---|---|---|
| `wav2vec2-base-960h-en` | en | 378 MB | MIT | commercial | https://pytorch.org/audio/stable/pipelines.html |
| `voxpopuli-base-10k-fr` | fr | 378 MB | CC-BY-NC-4.0 | non-commercial (opt-in) | https://pytorch.org/audio/stable/pipelines.html |
| `voxpopuli-base-10k-de` | de | 378 MB | CC-BY-NC-4.0 | non-commercial (opt-in) | https://pytorch.org/audio/stable/pipelines.html |
| `voxpopuli-base-10k-es` | es | 378 MB | CC-BY-NC-4.0 | non-commercial (opt-in) | https://pytorch.org/audio/stable/pipelines.html |
| `voxpopuli-base-10k-it` | it | 378 MB | CC-BY-NC-4.0 | non-commercial (opt-in) | https://pytorch.org/audio/stable/pipelines.html |
| `wav2vec2-large-xlsr-53-arabic` | ar | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-arabic |
| `wav2vec2-large-xlsr-catala` | ca | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/softcatala/wav2vec2-large-xlsr-catala |
| `wav2vec2-xls-r-300m-cs-250` | cs | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/comodoro/wav2vec2-xls-r-300m-cs-250 |
| `wav2vec2-xls-r-300m-ftspeech-da` | da | 1.26 GB | LicenseRef-ft-dk-terms (Danish Parliament's terms) | unknown (opt-in) | https://huggingface.co/saattrupdan/wav2vec2-xls-r-300m-ftspeech |
| `wav2vec2-large-xlsr-53-greek` | el | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-greek |
| `wav2vec2-large-xlsr-53-basque` | eu | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/stefan-it/wav2vec2-large-xlsr-53-basque |
| `wav2vec2-large-xlsr-53-persian` | fa | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-persian |
| `wav2vec2-large-xlsr-53-finnish` | fi | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-finnish |
| `wav2vec2-large-xlsr-galician` | gl | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/ifrz/wav2vec2-large-xlsr-galician |
| `wav2vec2-xls-r-300m-hebrew` | he | 1.26 GB | not stated | unknown (opt-in) | https://huggingface.co/imvladikon/wav2vec2-xls-r-300m-hebrew |
| `wav2vec2-large-xlsr-hindi` | hi | 1.26 GB | not stated | unknown (opt-in) | https://huggingface.co/theainerd/Wav2Vec2-large-xlsr-hindi |
| `wav2vec2-xls-r-parlaspeech-hr` | hr | 1.26 GB | not stated | unknown (opt-in) | https://huggingface.co/classla/wav2vec2-xls-r-parlaspeech-hr |
| `wav2vec2-large-xlsr-53-hungarian` | hu | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-hungarian |
| `wav2vec2-large-xlsr-53-japanese` | ja | 1.27 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-japanese |
| `wav2vec2-large-xlsr-georgian` | ka | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/xsway/wav2vec2-large-xlsr-georgian |
| `wav2vec2-large-xlsr-korean` | ko | 1.27 GB | Apache-2.0 | commercial | https://huggingface.co/kresnik/wav2vec2-large-xlsr-korean |
| `wav2vec2-large-xlsr-latvian-cv` | lv | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/jimregan/wav2vec2-large-xlsr-latvian-cv |
| `wav2vec2-large-xlsr-malayalam` | ml | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/gvs/wav2vec2-large-xlsr-malayalam |
| `wav2vec2-large-xlsr-53-dutch` | nl | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-dutch |
| `nb-wav2vec2-1b-nynorsk` | nn | 3.85 GB | Apache-2.0 | commercial | https://huggingface.co/NbAiLab/nb-wav2vec2-1b-nynorsk |
| `nb-wav2vec2-1b-bokmaal-v2` | no | 3.85 GB | Apache-2.0 | commercial | https://huggingface.co/NbAiLab/nb-wav2vec2-1b-bokmaal-v2 |
| `wav2vec2-large-xlsr-53-polish` | pl | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-polish |
| `wav2vec2-large-xlsr-53-portuguese` | pt | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-portuguese |
| `romanian-wav2vec2` | ro | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/gigant/romanian-wav2vec2 |
| `wav2vec2-large-xlsr-53-russian` | ru | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-russian |
| `wav2vec2-xls-r-300m-sk-cv8` | sk | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/comodoro/wav2vec2-xls-r-300m-sk-cv8 |
| `wav2vec2-large-xlsr-53-slovenian` | sl | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/anton-l/wav2vec2-large-xlsr-53-slovenian |
| `wav2vec2-large-voxrex-swedish` | sv | 1.26 GB | CC0-1.0 | commercial | https://huggingface.co/KBLab/wav2vec2-large-voxrex-swedish |
| `wav2vec2-large-xlsr-53-telugu` | te | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/anuragshas/wav2vec2-large-xlsr-53-telugu |
| `wav2vec2-large-xlsr-53-th` | th | 1.26 GB | CC-BY-SA-4.0 | commercial | https://huggingface.co/airesearch/wav2vec2-large-xlsr-53-th |
| `filipino-wav2vec2-l-xls-r-300m-official` | tl | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/Khalsuu/filipino-wav2vec2-l-xls-r-300m-official |
| `wav2vec2-xls-r-300m-cv7-turkish` | tr | 1.26 GB | CC-BY-4.0 | commercial | https://huggingface.co/mpoyraz/wav2vec2-xls-r-300m-cv7-turkish |
| `wav2vec2-xls-r-300m-uk-with-small-lm` | uk | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/Yehor/wav2vec2-xls-r-300m-uk-with-small-lm |
| `wav2vec2-large-xls-r-300m-urdu` | ur | 1.26 GB | Apache-2.0 | commercial | https://huggingface.co/kingabzpro/wav2vec2-large-xls-r-300m-Urdu |
| `wav2vec2-base-vi-vlsp2020` | vi | 385 MB | CC-BY-NC-4.0 | non-commercial (opt-in) | https://huggingface.co/nguyenvulebinh/wav2vec2-base-vi-vlsp2020 |
| `wav2vec2-large-xlsr-53-chinese-zh-cn` | zh | 1.28 GB | Apache-2.0 | commercial | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-chinese-zh-cn |

Four aligners have the catalogue status `experimental` because their weights' licence is
unknown: `wav2vec2-xls-r-300m-ftspeech-da` (the Danish Parliament's terms, not a licence the
catalogue classifies), and `wav2vec2-xls-r-300m-hebrew`, `wav2vec2-large-xlsr-hindi` and
`wav2vec2-xls-r-parlaspeech-hr` (no licence stated by the publisher). They install only with
`--accept-licence`, like every `unknown` model; `GET /v1/models` shows the status.

Sizes are the pinned downloads. Memory is what the loaded model holds, plus the working memory
a running job needs on top of it (`decode`; for Whisper it is for the default batch of 16 chunks).
The CPU figures marked measured come from an arm64 CPU with int8 CTranslate2 or float32 torch,
by model class: every aligner of the same architecture and size shares its figures (the base
wav2vec2 aligners: 1.15 GB loaded + 0.65 GB decode; the 1.26 GB large and XLS-R 300M aligners:
1.85 GB + 0.9 GB; the 3.85 GB 1B aligners: 4.6 GB + 0.9 GB). One model per class was measured
(`wav2vec2-base-960h-en`, `wav2vec2-large-xlsr-53-russian`, `nb-wav2vec2-1b-bokmaal-v2`,
`whisper-large-v3`); the catalogue marks the others of the class with `measured_as`, naming it.
The CUDA figures marked measured come from an H100 with float16; the base aligners hold 1.15 GB
there and the large ones 2.15 GB. The others are estimates.
[Measuring a model's memory](docs/development/measuring-model-memory.md) says how. A deployment changes
or adds entries with a catalogue overlay (`MODELS_OVERLAY_DIR`).

## Where the licences come from

Each licence above was read on 2026-12-05 from the source named here (no weights were
downloaded to check them):

- **Hugging Face Hub models:** the `license` field of the model card at the pinned repository,
  as the hub's API reports it (`https://huggingface.co/api/models/<repo>`), and the repository's
  files. Two need a note:
  - `wav2vec2-large-xlsr-galician`: the card's metadata block says `license: apache-2.0`, but a
    heading above the block keeps the hub from reading it, so the hub shows no licence. The
    catalogue records Apache-2.0 from the card.
  - `wav2vec2-xls-r-300m-hebrew`, `wav2vec2-large-xlsr-hindi`, `wav2vec2-xls-r-parlaspeech-hr`:
    neither the card nor any file of the repository states a licence: unknown, `experimental`.
- **Whisper:** OpenAI's repository states that the code and the model weights are released under
  the MIT licence (https://github.com/openai/whisper/blob/main/LICENSE); the CTranslate2
  conversions the catalogue pins carry the hub tag `license: mit`.
- **GigaAM v4:** the publisher's repository is MIT (https://github.com/salute-developers/GigaAM)
  and its README lists the `v4_ctc` checkpoint; the publisher's hub card for the same weights,
  `ai-sage/GigaAM-v4`, says `license: mit`.
- **pyannote community-1:** CC-BY-4.0 on the hub card; the speaker-embedding and segmentation
  weights are files of the same repository, under the same licence. Gated: accept its
  conditions on the hub first.
- **Silero VAD:** the repository's `LICENSE` file is MIT (https://github.com/snakers4/silero-vad);
  the weights ship inside the faster-whisper wheel (MIT).
- **torchaudio bundles:** wav2vec 2.0 base 960h (fairseq, MIT) and VoxPopuli ASR (CC-BY-NC-4.0)
  as torchaudio's pipeline documentation lists them.

## Attributions

- `wav2vec2-base-960h-en`: wav2vec 2.0 base, LibriSpeech 960h, by Meta AI (fairseq, MIT), torchaudio bundle. https://pytorch.org/audio/stable/pipelines.html
- `voxpopuli-base-10k-fr`: VoxPopuli wav2vec 2.0 ASR by Meta AI (CC-BY-NC-4.0), torchaudio bundle. https://pytorch.org/audio/stable/pipelines.html
- `voxpopuli-base-10k-de`: VoxPopuli wav2vec 2.0 ASR by Meta AI (CC-BY-NC-4.0), torchaudio bundle. https://pytorch.org/audio/stable/pipelines.html
- `voxpopuli-base-10k-es`: VoxPopuli wav2vec 2.0 ASR by Meta AI (CC-BY-NC-4.0), torchaudio bundle. https://pytorch.org/audio/stable/pipelines.html
- `voxpopuli-base-10k-it`: VoxPopuli wav2vec 2.0 ASR by Meta AI (CC-BY-NC-4.0), torchaudio bundle. https://pytorch.org/audio/stable/pipelines.html
- `wav2vec2-large-xlsr-53-arabic`: jonatasgrosman/wav2vec2-large-xlsr-53-arabic on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-arabic
- `wav2vec2-large-xlsr-catala`: softcatala/wav2vec2-large-xlsr-catala on the Hugging Face Hub (Apache-2.0). https://huggingface.co/softcatala/wav2vec2-large-xlsr-catala
- `wav2vec2-xls-r-300m-cs-250`: comodoro/wav2vec2-xls-r-300m-cs-250 on the Hugging Face Hub (Apache-2.0). https://huggingface.co/comodoro/wav2vec2-xls-r-300m-cs-250
- `wav2vec2-xls-r-300m-ftspeech-da`: saattrupdan/wav2vec2-xls-r-300m-ftspeech on the Hugging Face Hub (licence: the Danish Parliament's terms, no SPDX id). https://huggingface.co/saattrupdan/wav2vec2-xls-r-300m-ftspeech
- `wav2vec2-large-xlsr-53-greek`: jonatasgrosman/wav2vec2-large-xlsr-53-greek on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-greek
- `wav2vec2-large-xlsr-53-basque`: stefan-it/wav2vec2-large-xlsr-53-basque on the Hugging Face Hub (Apache-2.0). https://huggingface.co/stefan-it/wav2vec2-large-xlsr-53-basque
- `wav2vec2-large-xlsr-53-persian`: jonatasgrosman/wav2vec2-large-xlsr-53-persian on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-persian
- `wav2vec2-large-xlsr-53-finnish`: jonatasgrosman/wav2vec2-large-xlsr-53-finnish on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-finnish
- `wav2vec2-large-xlsr-galician`: ifrz/wav2vec2-large-xlsr-galician on the Hugging Face Hub (Apache-2.0). https://huggingface.co/ifrz/wav2vec2-large-xlsr-galician
- `wav2vec2-xls-r-300m-hebrew`: imvladikon/wav2vec2-xls-r-300m-hebrew on the Hugging Face Hub (licence not stated). https://huggingface.co/imvladikon/wav2vec2-xls-r-300m-hebrew
- `wav2vec2-large-xlsr-hindi`: theainerd/Wav2Vec2-large-xlsr-hindi on the Hugging Face Hub (licence not stated). https://huggingface.co/theainerd/Wav2Vec2-large-xlsr-hindi
- `wav2vec2-xls-r-parlaspeech-hr`: classla/wav2vec2-xls-r-parlaspeech-hr on the Hugging Face Hub (licence not stated). https://huggingface.co/classla/wav2vec2-xls-r-parlaspeech-hr
- `wav2vec2-large-xlsr-53-hungarian`: jonatasgrosman/wav2vec2-large-xlsr-53-hungarian on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-hungarian
- `wav2vec2-large-xlsr-53-japanese`: jonatasgrosman/wav2vec2-large-xlsr-53-japanese on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-japanese
- `wav2vec2-large-xlsr-georgian`: xsway/wav2vec2-large-xlsr-georgian on the Hugging Face Hub (Apache-2.0). https://huggingface.co/xsway/wav2vec2-large-xlsr-georgian
- `wav2vec2-large-xlsr-korean`: kresnik/wav2vec2-large-xlsr-korean on the Hugging Face Hub (Apache-2.0). https://huggingface.co/kresnik/wav2vec2-large-xlsr-korean
- `wav2vec2-large-xlsr-latvian-cv`: jimregan/wav2vec2-large-xlsr-latvian-cv on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jimregan/wav2vec2-large-xlsr-latvian-cv
- `wav2vec2-large-xlsr-malayalam`: gvs/wav2vec2-large-xlsr-malayalam on the Hugging Face Hub (Apache-2.0). https://huggingface.co/gvs/wav2vec2-large-xlsr-malayalam
- `wav2vec2-large-xlsr-53-dutch`: jonatasgrosman/wav2vec2-large-xlsr-53-dutch on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-dutch
- `nb-wav2vec2-1b-nynorsk`: NbAiLab/nb-wav2vec2-1b-nynorsk on the Hugging Face Hub (Apache-2.0). https://huggingface.co/NbAiLab/nb-wav2vec2-1b-nynorsk
- `nb-wav2vec2-1b-bokmaal-v2`: NbAiLab/nb-wav2vec2-1b-bokmaal-v2 on the Hugging Face Hub (Apache-2.0). https://huggingface.co/NbAiLab/nb-wav2vec2-1b-bokmaal-v2
- `wav2vec2-large-xlsr-53-polish`: jonatasgrosman/wav2vec2-large-xlsr-53-polish on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-polish
- `wav2vec2-large-xlsr-53-portuguese`: jonatasgrosman/wav2vec2-large-xlsr-53-portuguese on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-portuguese
- `romanian-wav2vec2`: gigant/romanian-wav2vec2 on the Hugging Face Hub (Apache-2.0). https://huggingface.co/gigant/romanian-wav2vec2
- `wav2vec2-large-xlsr-53-russian`: jonatasgrosman/wav2vec2-large-xlsr-53-russian on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-russian
- `wav2vec2-xls-r-300m-sk-cv8`: comodoro/wav2vec2-xls-r-300m-sk-cv8 on the Hugging Face Hub (Apache-2.0). https://huggingface.co/comodoro/wav2vec2-xls-r-300m-sk-cv8
- `wav2vec2-large-xlsr-53-slovenian`: anton-l/wav2vec2-large-xlsr-53-slovenian on the Hugging Face Hub (Apache-2.0). https://huggingface.co/anton-l/wav2vec2-large-xlsr-53-slovenian
- `wav2vec2-large-voxrex-swedish`: KBLab/wav2vec2-large-voxrex-swedish on the Hugging Face Hub (CC0-1.0). https://huggingface.co/KBLab/wav2vec2-large-voxrex-swedish
- `wav2vec2-large-xlsr-53-telugu`: anuragshas/wav2vec2-large-xlsr-53-telugu on the Hugging Face Hub (Apache-2.0). https://huggingface.co/anuragshas/wav2vec2-large-xlsr-53-telugu
- `wav2vec2-large-xlsr-53-th`: airesearch/wav2vec2-large-xlsr-53-th on the Hugging Face Hub (CC-BY-SA-4.0). https://huggingface.co/airesearch/wav2vec2-large-xlsr-53-th
- `filipino-wav2vec2-l-xls-r-300m-official`: Khalsuu/filipino-wav2vec2-l-xls-r-300m-official on the Hugging Face Hub (Apache-2.0). https://huggingface.co/Khalsuu/filipino-wav2vec2-l-xls-r-300m-official
- `wav2vec2-xls-r-300m-cv7-turkish`: mpoyraz/wav2vec2-xls-r-300m-cv7-turkish on the Hugging Face Hub (CC-BY-4.0). https://huggingface.co/mpoyraz/wav2vec2-xls-r-300m-cv7-turkish
- `wav2vec2-xls-r-300m-uk-with-small-lm`: Yehor/wav2vec2-xls-r-300m-uk-with-small-lm on the Hugging Face Hub (Apache-2.0). https://huggingface.co/Yehor/wav2vec2-xls-r-300m-uk-with-small-lm
- `wav2vec2-large-xls-r-300m-urdu`: kingabzpro/wav2vec2-large-xls-r-300m-Urdu on the Hugging Face Hub (Apache-2.0). https://huggingface.co/kingabzpro/wav2vec2-large-xls-r-300m-Urdu
- `wav2vec2-base-vi-vlsp2020`: nguyenvulebinh/wav2vec2-base-vi-vlsp2020 on the Hugging Face Hub (CC-BY-NC-4.0). https://huggingface.co/nguyenvulebinh/wav2vec2-base-vi-vlsp2020
- `wav2vec2-large-xlsr-53-chinese-zh-cn`: jonatasgrosman/wav2vec2-large-xlsr-53-chinese-zh-cn on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-chinese-zh-cn
- `gigaam-v4-ctc`: GigaAM v4 by Salute Developers (MIT). https://github.com/salute-developers/GigaAM/blob/main/LICENSE
- `pyannote-community-1`: pyannote speaker-diarization-community-1 by pyannoteAI (CC-BY-4.0). https://huggingface.co/pyannote/speaker-diarization-community-1
- `silero-vad-v6`: Silero VAD by Silero Team (MIT). https://github.com/snakers4/silero-vad
- `whisper-th-large-v3-combined`: Thonburian Whisper (biodatlab/whisper-th-large-v3-combined), Apache-2.0. https://huggingface.co/biodatlab/whisper-th-large-v3-combined
- `whisper-base`: Whisper by OpenAI (MIT), CTranslate2 conversion by its publisher on the Hugging Face Hub. https://github.com/openai/whisper/blob/main/LICENSE
- `whisper-small`: Whisper by OpenAI (MIT), CTranslate2 conversion by its publisher on the Hugging Face Hub. https://github.com/openai/whisper/blob/main/LICENSE
- `whisper-medium`: Whisper by OpenAI (MIT), CTranslate2 conversion by its publisher on the Hugging Face Hub. https://github.com/openai/whisper/blob/main/LICENSE
- `whisper-large-v3-turbo`: Whisper by OpenAI (MIT), CTranslate2 conversion by its publisher on the Hugging Face Hub. https://github.com/openai/whisper/blob/main/LICENSE
- `whisper-large-v3`: Whisper by OpenAI (MIT), CTranslate2 conversion by its publisher on the Hugging Face Hub. https://github.com/openai/whisper/blob/main/LICENSE

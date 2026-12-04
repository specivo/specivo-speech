# Models

Specivo Speech ships no model weights. Its catalogue (`src/specivo_speech/registry/models/*.yaml`)
lists the models it can run, each pinned to a commit of its hub repository (or to fixed URLs) with
the size and sha256 of every file. An operator installs the ones a deployment needs; the weights are
downloaded from their publishers then, under the publishers' licences, which this file names. Check
a model's licence (and `commercial_use`) before you install it: once installed, a model is
chosen automatically for the languages it covers (for example the CC-BY-NC-4.0 VoxPopuli aligners
for French, German, Spanish and Italian).

## Installing

```sh
specivo-speech models list                         # the catalogue, and what is installed here
specivo-speech models install whisper-small silero-vad-v6 wav2vec2-base-960h-en
specivo-speech models install whisper-th-large-v3-combined --device cuda   # converted on install
HF_TOKEN=... specivo-speech models install pyannote-community-1 --accept-terms pyannote-community-1
specivo-speech models verify                       # re-hash what is installed
```

In compose: `docker compose run --rm models install ...` (the `models` service, profile `tools`,
the only one that writes the models directory). Workers mount the directory read-only
(`MODELS_READ_ONLY=true`, the default), never download, and register the models they can load;
`GET /v1/capabilities` shows them. Install the same models on every inference worker: any of
them may take a job, so only the models all of them have are routed to (the API logs the others).
A transcription that no installed model can serve is refused when it is submitted.

`whisper-th-large-v3-combined` is a Transformers checkpoint: `models install` converts it to
CTranslate2 (int8 for CPU, float16 for CUDA; give `--device` of the workers that run it). The
conversion needs about 4 GB of memory beyond the download (3.2 GB); the model needs about 10 GB of
GPU memory, like Whisper large-v3.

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

| Id | Languages | Tier | Size | Memory (estimate) | Weights licence | Commercial use |
|---|---|---|---|---|---|---|
| `gigaam-v4-ctc` | ru | balanced | 472 MB | cuda 2.0 GB, cpu 1.9 GB (measured) | not stated | unknown |
| `whisper-th-large-v3-combined` | th | accurate | 3.22 GB | cuda 10.0 GB, cpu 10.0 GB | Apache-2.0 | yes |
| `whisper-base` | 99 languages | fast | 148 MB | cuda 1.0 GB, cpu 1.5 GB | MIT | yes |
| `whisper-small` | 99 languages | fast | 486 MB | cuda 2.0 GB, cpu 7.5 GB (measured) | MIT | yes |
| `whisper-medium` | 99 languages | balanced | 1.53 GB | cuda 4.0 GB, cpu 5.0 GB | MIT | yes |
| `whisper-large-v3-turbo` | 100 languages | balanced | 1.62 GB | cuda 6.0 GB, cpu 6.0 GB | MIT | yes |
| `whisper-large-v3` | 100 languages | accurate | 3.09 GB | cuda 10.0 GB, cpu 10.0 GB | MIT | yes |

### Voice activity

| Id | Languages | Tier | Size | Memory (estimate) | Weights licence | Commercial use |
|---|---|---|---|---|---|---|
| `silero-vad-v6` | - | - | in the faster-whisper wheel | cpu 0.1 GB, cuda 0.1 GB | MIT | yes |

### Speaker separation

| Id | Languages | Tier | Size | Memory (estimate) | Weights licence | Commercial use |
|---|---|---|---|---|---|---|
| `pyannote-community-1` | - | - | 33 MB | cuda 1.5 GB, cpu 1.5 GB | CC-BY-4.0 | yes |

### Aligners (word timings)

| Id | Language | Size | Weights licence | Commercial use | Source |
|---|---|---|---|---|---|
| `wav2vec2-base-960h-en` | en | 378 MB | MIT | yes | https://pytorch.org/audio/stable/pipelines.html |
| `voxpopuli-base-10k-fr` | fr | 378 MB | CC-BY-NC-4.0 | no | https://pytorch.org/audio/stable/pipelines.html |
| `voxpopuli-base-10k-de` | de | 378 MB | CC-BY-NC-4.0 | no | https://pytorch.org/audio/stable/pipelines.html |
| `voxpopuli-base-10k-es` | es | 378 MB | CC-BY-NC-4.0 | no | https://pytorch.org/audio/stable/pipelines.html |
| `voxpopuli-base-10k-it` | it | 378 MB | CC-BY-NC-4.0 | no | https://pytorch.org/audio/stable/pipelines.html |
| `wav2vec2-large-xlsr-53-arabic` | ar | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-arabic |
| `wav2vec2-large-xlsr-catala` | ca | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/softcatala/wav2vec2-large-xlsr-catala |
| `wav2vec2-xls-r-300m-cs-250` | cs | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/comodoro/wav2vec2-xls-r-300m-cs-250 |
| `wav2vec2-xls-r-300m-ftspeech-da` | da | 1.26 GB | not stated | unknown | https://huggingface.co/saattrupdan/wav2vec2-xls-r-300m-ftspeech |
| `wav2vec2-large-xlsr-53-greek` | el | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-greek |
| `wav2vec2-large-xlsr-53-basque` | eu | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/stefan-it/wav2vec2-large-xlsr-53-basque |
| `wav2vec2-large-xlsr-53-persian` | fa | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-persian |
| `wav2vec2-large-xlsr-53-finnish` | fi | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-finnish |
| `wav2vec2-large-xlsr-galician` | gl | 1.26 GB | not stated | unknown | https://huggingface.co/ifrz/wav2vec2-large-xlsr-galician |
| `wav2vec2-xls-r-300m-hebrew` | he | 1.26 GB | not stated | unknown | https://huggingface.co/imvladikon/wav2vec2-xls-r-300m-hebrew |
| `wav2vec2-large-xlsr-hindi` | hi | 1.26 GB | not stated | unknown | https://huggingface.co/theainerd/Wav2Vec2-large-xlsr-hindi |
| `wav2vec2-xls-r-parlaspeech-hr` | hr | 1.26 GB | not stated | unknown | https://huggingface.co/classla/wav2vec2-xls-r-parlaspeech-hr |
| `wav2vec2-large-xlsr-53-hungarian` | hu | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-hungarian |
| `wav2vec2-large-xlsr-53-japanese` | ja | 1.27 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-japanese |
| `wav2vec2-large-xlsr-georgian` | ka | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/xsway/wav2vec2-large-xlsr-georgian |
| `wav2vec2-large-xlsr-korean` | ko | 1.27 GB | Apache-2.0 | yes | https://huggingface.co/kresnik/wav2vec2-large-xlsr-korean |
| `wav2vec2-large-xlsr-latvian-cv` | lv | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/jimregan/wav2vec2-large-xlsr-latvian-cv |
| `wav2vec2-large-xlsr-malayalam` | ml | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/gvs/wav2vec2-large-xlsr-malayalam |
| `wav2vec2-large-xlsr-53-dutch` | nl | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-dutch |
| `nb-wav2vec2-1b-nynorsk` | nn | 3.85 GB | Apache-2.0 | yes | https://huggingface.co/NbAiLab/nb-wav2vec2-1b-nynorsk |
| `nb-wav2vec2-1b-bokmaal-v2` | no | 3.85 GB | Apache-2.0 | yes | https://huggingface.co/NbAiLab/nb-wav2vec2-1b-bokmaal-v2 |
| `wav2vec2-large-xlsr-53-polish` | pl | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-polish |
| `wav2vec2-large-xlsr-53-portuguese` | pt | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-portuguese |
| `romanian-wav2vec2` | ro | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/gigant/romanian-wav2vec2 |
| `wav2vec2-large-xlsr-53-russian` | ru | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-russian |
| `wav2vec2-xls-r-300m-sk-cv8` | sk | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/comodoro/wav2vec2-xls-r-300m-sk-cv8 |
| `wav2vec2-large-xlsr-53-slovenian` | sl | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/anton-l/wav2vec2-large-xlsr-53-slovenian |
| `wav2vec2-large-voxrex-swedish` | sv | 1.26 GB | CC0-1.0 | yes | https://huggingface.co/KBLab/wav2vec2-large-voxrex-swedish |
| `wav2vec2-large-xlsr-53-telugu` | te | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/anuragshas/wav2vec2-large-xlsr-53-telugu |
| `wav2vec2-large-xlsr-53-th` | th | 1.26 GB | CC-BY-SA-4.0 | yes | https://huggingface.co/airesearch/wav2vec2-large-xlsr-53-th |
| `filipino-wav2vec2-l-xls-r-300m-official` | tl | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/Khalsuu/filipino-wav2vec2-l-xls-r-300m-official |
| `wav2vec2-xls-r-300m-cv7-turkish` | tr | 1.26 GB | CC-BY-4.0 | yes | https://huggingface.co/mpoyraz/wav2vec2-xls-r-300m-cv7-turkish |
| `wav2vec2-xls-r-300m-uk-with-small-lm` | uk | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/Yehor/wav2vec2-xls-r-300m-uk-with-small-lm |
| `wav2vec2-large-xls-r-300m-urdu` | ur | 1.26 GB | Apache-2.0 | yes | https://huggingface.co/kingabzpro/wav2vec2-large-xls-r-300m-Urdu |
| `wav2vec2-base-vi-vlsp2020` | vi | 385 MB | CC-BY-NC-4.0 | no | https://huggingface.co/nguyenvulebinh/wav2vec2-base-vi-vlsp2020 |
| `wav2vec2-large-xlsr-53-chinese-zh-cn` | zh | 1.28 GB | Apache-2.0 | yes | https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-chinese-zh-cn |

Sizes are the pinned downloads; memory is an estimate unless marked measured. A deployment changes
or adds entries with a catalogue overlay (`MODELS_OVERLAY_DIR`).

## Attributions

- `wav2vec2-base-960h-en`: wav2vec 2.0 base, LibriSpeech 960h, by Meta AI (fairseq, MIT), torchaudio bundle. https://pytorch.org/audio/stable/pipelines.html
- `voxpopuli-base-10k-fr`: VoxPopuli wav2vec 2.0 ASR by Meta AI (CC-BY-NC-4.0), torchaudio bundle. https://pytorch.org/audio/stable/pipelines.html
- `voxpopuli-base-10k-de`: VoxPopuli wav2vec 2.0 ASR by Meta AI (CC-BY-NC-4.0), torchaudio bundle. https://pytorch.org/audio/stable/pipelines.html
- `voxpopuli-base-10k-es`: VoxPopuli wav2vec 2.0 ASR by Meta AI (CC-BY-NC-4.0), torchaudio bundle. https://pytorch.org/audio/stable/pipelines.html
- `voxpopuli-base-10k-it`: VoxPopuli wav2vec 2.0 ASR by Meta AI (CC-BY-NC-4.0), torchaudio bundle. https://pytorch.org/audio/stable/pipelines.html
- `wav2vec2-large-xlsr-53-arabic`: jonatasgrosman/wav2vec2-large-xlsr-53-arabic on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-arabic
- `wav2vec2-large-xlsr-catala`: softcatala/wav2vec2-large-xlsr-catala on the Hugging Face Hub (Apache-2.0). https://huggingface.co/softcatala/wav2vec2-large-xlsr-catala
- `wav2vec2-xls-r-300m-cs-250`: comodoro/wav2vec2-xls-r-300m-cs-250 on the Hugging Face Hub (Apache-2.0). https://huggingface.co/comodoro/wav2vec2-xls-r-300m-cs-250
- `wav2vec2-xls-r-300m-ftspeech-da`: saattrupdan/wav2vec2-xls-r-300m-ftspeech on the Hugging Face Hub (licence not stated). https://huggingface.co/saattrupdan/wav2vec2-xls-r-300m-ftspeech
- `wav2vec2-large-xlsr-53-greek`: jonatasgrosman/wav2vec2-large-xlsr-53-greek on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-greek
- `wav2vec2-large-xlsr-53-basque`: stefan-it/wav2vec2-large-xlsr-53-basque on the Hugging Face Hub (Apache-2.0). https://huggingface.co/stefan-it/wav2vec2-large-xlsr-53-basque
- `wav2vec2-large-xlsr-53-persian`: jonatasgrosman/wav2vec2-large-xlsr-53-persian on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-persian
- `wav2vec2-large-xlsr-53-finnish`: jonatasgrosman/wav2vec2-large-xlsr-53-finnish on the Hugging Face Hub (Apache-2.0). https://huggingface.co/jonatasgrosman/wav2vec2-large-xlsr-53-finnish
- `wav2vec2-large-xlsr-galician`: ifrz/wav2vec2-large-xlsr-galician on the Hugging Face Hub (licence not stated). https://huggingface.co/ifrz/wav2vec2-large-xlsr-galician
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
- `gigaam-v4-ctc`: GigaAM by Salute Developers (code MIT; the weights' licence is not stated). https://github.com/salute-developers/GigaAM
- `pyannote-community-1`: pyannote speaker-diarization-community-1 by pyannoteAI (CC-BY-4.0). https://huggingface.co/pyannote/speaker-diarization-community-1
- `silero-vad-v6`: Silero VAD by Silero Team (MIT). https://github.com/snakers4/silero-vad
- `whisper-th-large-v3-combined`: Thonburian Whisper (biodatlab/whisper-th-large-v3-combined), Apache-2.0. https://huggingface.co/biodatlab/whisper-th-large-v3-combined
- `whisper-base`: Whisper by OpenAI (MIT), CTranslate2 conversion by its publisher on the Hugging Face Hub. https://github.com/openai/whisper/blob/main/LICENSE
- `whisper-small`: Whisper by OpenAI (MIT), CTranslate2 conversion by its publisher on the Hugging Face Hub. https://github.com/openai/whisper/blob/main/LICENSE
- `whisper-medium`: Whisper by OpenAI (MIT), CTranslate2 conversion by its publisher on the Hugging Face Hub. https://github.com/openai/whisper/blob/main/LICENSE
- `whisper-large-v3-turbo`: Whisper by OpenAI (MIT), CTranslate2 conversion by its publisher on the Hugging Face Hub. https://github.com/openai/whisper/blob/main/LICENSE
- `whisper-large-v3`: Whisper by OpenAI (MIT), CTranslate2 conversion by its publisher on the Hugging Face Hub. https://github.com/openai/whisper/blob/main/LICENSE

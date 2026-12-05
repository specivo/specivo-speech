# Conversions

*Added in 0.2.0.*

A conversion job turns one audio stream of an uploaded file, audio or video, into audio in a
format you choose: a small copy for playback in a browser, the audio the recognisers take, or
a lossless archive copy. A media worker writes the output and checks it before the job
succeeds, so a job never reports a file it did not verify.

## Create a conversion

Upload the file first (`POST /v1/files`), then:

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: convert-$(uuidgen)" \
  -d '{"file_id": "FILE_ID", "preset": "playback", "loudness": "speech", "client_ref": "upload-4821"}' \
  "$SPEECH_URL/v1/conversions"
```

The answer is `202` with the job (`type: conversion`, `status: queued`) and its `Location`,
`/v1/jobs/{id}`. The key needs the `batch` scope. The body is JSON only (`415` otherwise).
Follow the job as any other ([Following a job](polling.md)) or register a
[webhook](webhooks.md): conversions send `job.succeeded`, `job.failed` and `job.cancelled`
like transcriptions.

## Presets

| Preset | Codec | Sample rate | Channels | Bit rate | Container |
|---|---|---|---|---|---|
| `playback` | Opus | 48 kHz | mono | 32 kbit/s per channel | WebM (default) or Ogg (`container: ogg`) |
| `playback-aac` | AAC-LC | 44.1 kHz | mono | 64 kbit/s per channel | M4A, index at the front |
| `recognition` | FLAC, 16 bit | 16 kHz | mono | lossless | FLAC |
| `archive` | FLAC | the source's, at most 192 kHz (48 kHz when the source states none) | the source's, at most 8 | lossless | FLAC |

- **`playback`** is the small one: about 14 MB per hour of mono speech, royalty-free. Current
  versions of the major browsers play Opus in WebM; check the oldest browsers and devices you
  support, and use `playback-aac` where Opus is not played (older Apple devices). Ogg suits
  clients that expect it (chat platforms send voice messages as Ogg Opus).
- **`playback-aac`** plays everywhere, including older Apple devices and media players: about
  29 MB per hour. The index (`moov`) comes before the audio, so playback starts while the file
  downloads.
- **`recognition`** is what the recognisers take. A transcription makes its own copy when it
  needs one; ask for this preset when you want to keep or check it yourself.
- **`archive`** keeps the audio lossless at its own rate and channels, without the video, for a
  file you want to keep small but exact.

Metadata (titles, device names, locations), chapters, video, subtitles and data streams are
never copied into an output.

## Options

| Field | Values | Default |
|---|---|---|
| `preset` | `playback`, `playback-aac`, `recognition`, `archive` | Required |
| `container` | `webm`, `ogg`; `playback` only | `webm` for `playback` |
| `channels` | `mono`, `keep`, `split` | `keep` for `archive`, else `mono` |
| `loudness` | `none`, `speech`; playback presets only | `none` |
| `stream` | Which audio stream, from 0, counting audio streams only | 0 |
| `start_ms`, `end_ms` | A clip, in milliseconds of the source; `end_ms` at least 100 ms after `start_ms` | The whole stream |
| `priority` | 0 to 9, up to the tenant's maximum | 5 |
| `retention` | `{"source": "keep"}` or `{"source": "delete_on_success"}` | `keep` |
| `client_ref`, `metadata` | Your own reference and JSON, returned unchanged | None |

- **`channels`:** `mono` mixes down to one channel. `keep` keeps the source's channels, at
  most 2 for the playback presets (more are mixed down to stereo, and the bit rate doubles) and
  8 for the archive; recognition audio is always mono. `split` writes one mono output per
  channel of the stream, in channel order, for two-channel call recordings where each side has
  its own channel (at most 8 channels; more fail the job with `too_many_channels`).
- **`loudness: speech`** normalises to about -16 LUFS (EBU R128, single pass, true peak
  -1.5 dBTP), so quiet and loud recordings play at a similar level. It is not offered for
  `recognition` (models are trained on unprocessed speech) or `archive` (lossless means
  unchanged).
- **A clip** past the end of the recording ends with it. A clip that starts at or after the end
  fails the job with `clip_out_of_range`. The whole file must still be within the deployment's
  limits: a clip of a recording longer than `MEDIA_MAX_DURATION_SECS` fails with
  `duration_too_long`.

The request is checked when you send it. A combination the preset does not take (a `container`
for anything but `playback`, `loudness: speech` for `recognition` or `archive`,
`channels: keep` for `recognition`, a clip shorter than 100 ms) and unknown fields are refused
with `422 invalid_params`, naming the field. When the file was probed before (its `media` is
set, see `GET /v1/files/{id}`), a `stream` it does not have and a `start_ms` at or after its end
(audio-only files) are refused the same way; otherwise the job fails with `stream_not_found` or `clip_out_of_range`.

## Verification

Before the job succeeds, every output is checked:

1. **Format.** A probe of the output shows exactly one stream, audio, with the preset's codec,
   sample rate and channel count.
2. **It decodes.** The output is decoded from start to end. A file that does not decode fails.
3. **It holds what its header says.** The decoded duration and the duration the container
   states agree within the tolerance: a truncated file whose header still claims the whole
   length fails.
4. **It holds what was asked.** For an audio-only source whose duration is exact, the decoded
   duration matches the source's (or the clip's length) within the tolerance. For a video file,
   or a source whose duration is only an estimate (raw AAC, MP3 without an index, MPEG-TS),
   the output must hold at least half of what the source's header claims, and a clip no more
   than its length. Never longer than the deployment's `MEDIA_MAX_DURATION_SECS`.

The tolerance is 200 ms plus 0.5 % of the duration: encoders add or drop a few milliseconds at
the edges, and the loudness filter adds up to about 100 ms.

A failed check fails the job with `media_check_failed` and keeps nothing: no output file, no
blob.

## Results

A succeeded job's `result`:

```json
{
  "output_file_ids": ["0193b340-1c2d-7e3f-8a4b-5c6d7e8f9a0b"],
  "outputs": [
    {"file_id": "0193b340-1c2d-7e3f-8a4b-5c6d7e8f9a0b", "channel": null, "container": "webm",
     "codec": "opus", "sample_rate": 48000, "channels": 1, "bitrate_kbps": 32, "duration_ms": 1824310}
  ],
  "time_map": {
    "format": "speech-time-map", "version": 1,
    "job_id": "0193b33f-0a0b-7c0d-8e0f-101112131415",
    "source_file_id": "0193b2f0-5b11-7aa0-8f3e-1c9d4b7a6e52",
    "source_duration_ms": 1824300, "output_duration_ms": 1824310, "identity": true,
    "spans": [{"kind": "keep", "src_start_ms": 0, "src_end_ms": 1824300, "out_start_ms": 0, "out_end_ms": 1824300}]
  }
}
```

- **`output_file_ids`** are files of their own (`GET /v1/files/{id}`,
  `GET /v1/files/{id}/content`): `role: converted`, `derived_from` the input, `media` their
  probe. With `split`, one per channel in channel order; `outputs[].channel` names the source
  channel.
- **`outputs`** gives each output's format and its decoded duration, in the same order.
- **`time_map`** says where a moment of the source is in the output, so you can move your own
  timestamps. Spans follow the source in order without gaps. A time `t` in a `keep` span maps to
  `out_start_ms + (t - src_start_ms)`; a time in a `cut` span maps to `out_start_ms`. A whole
  conversion is the identity (`identity: true`, one `keep` span). A clip has a `cut` before it
  (when `start_ms` > 0), a `keep` for the clip, and a `cut` after it (when the source is longer).
  `source_duration_ms` is null when the source's duration is not known: the duration a video's
  header states, or an estimate (raw AAC, MP3 without an index), is not measured by a clip. The
  last span then ends where the output ends. The same format describes
  [edits](edits.md#the-time-map); its JSON Schema is `schemas/speech-time-map-1.json`. Since
  0.2.0 the map also names `output_file_id` (null when a `split` made several outputs).

The input's own `media` is filled in by the first conversion or transcription that reads it
(not by a clip of a file whose duration was not exact). Usage records count the audio of every
output, so a `split` of a one-hour stereo recording counts two hours.

## Errors

At submit: `404` (no such file of your tenant), `409` `file_not_ready`, `file_deleted`,
`file_failed`, `idempotency_key_reused`, `idempotency_key_in_progress`, `415` (not JSON),
`422` `invalid_params`, `priority_not_allowed`.

A failed job's `error.code`:

| Code | Why |
|---|---|
| `unsupported_input` | The file could not be read as audio or video, or a tool crashed on it |
| `format_not_allowed` | A container that is never accepted (playlists, concat scripts, manifests) |
| `no_audio_stream`, `too_many_streams`, `duration_too_long`, `file_too_large` | What the media worker never processes |
| `stream_not_found` | The `stream` does not exist in the file |
| `clip_out_of_range` | `start_ms` is after the end of the recording |
| `too_many_channels` | `split` of a stream with more than 8 channels |
| `media_limit_exceeded` | A time, CPU, memory or size limit of the deployment, including `MEDIA_MAX_OUTPUT_BYTES` for all outputs together |
| `media_check_failed` | An output did not pass its checks |
| `media_failed` | A tool was killed twice, or no attempt was left |
| `source_missing` | The input was deleted while the job ran |
| `invalid_request` | The stored request cannot be run by this worker (an older worker during an upgrade) |

None is retried automatically (`retryable: false`). The same request fails the same way again,
except `media_failed` and `media_limit_exceeded` (on a less busy deployment, or after the
operator raised a limit). A deployment whose ffmpeg lacks the `libopus` or `aac` encoder fails
those presets with `unsupported_input`, which then says nothing about the file.

## Deleting

- **`DELETE /v1/jobs/{id}`** deletes the job and its outputs (they become `deleted`, their
  content is removed), never its input. A job that is still queued or running answers
  `409 job_active`; an output that another queued or running job reads answers
  `409 file_in_use`.
- **`DELETE /v1/files/{output}`** deletes one output and keeps the job.
- **Deleting the input** (`DELETE /v1/files/{input}`) deletes its conversions too: they hold the
  same audio, so a deleted recording leaves no copy behind (added in 0.2.0). An
  [edit's](edits.md) output holds other audio and stays. `retention.source: delete_on_success`
  deletes the input but keeps the outputs of the job that asked for it.
- Every deletion writes a receipt, named in the `Deletion-Receipt` header of the `204`
  ([Deletion receipts](edits.md#deletion-receipts)).

## What's next

- [Following a job](polling.md)
- [Webhooks](webhooks.md)
- [Errors](errors.md)
- [The media sandbox](../security/media-sandbox.md): how ffmpeg runs

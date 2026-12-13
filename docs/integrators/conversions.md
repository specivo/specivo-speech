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

### A format of your own

*Added in 0.4.0.*

When no preset fits, send a `format` instead of the `preset`. Only `codec` is required:

```json
{"file_id": "FILE_ID", "format": {"codec": "mp3", "sample_rate": 44100, "bitrate_kbps": 128}, "channels": "keep"}
```

| `codec` | `container` | Default `sample_rate` | Default `bitrate_kbps` | What it is |
|---|---|---|---|---|
| `opus` | `webm` (default), `ogg` | 48000 | 32 per channel | Small, for browsers and chat |
| `aac` | `m4a` | 44100 | 64 per channel | AAC-LC, index at the front |
| `mp3` | `mp3` | 44100 | 64 per channel | Constant bit rate, plays everywhere |
| `flac` | `flac` | the source's | none | Lossless; 16 bit from a 16-bit source, else 24 |
| `pcm_s16le` | `wav` | the source's | none | Uncompressed, 16 bit |

The bit rates, of all channels of a file together:

| Codec | Sample rate | `bitrate_kbps` |
|---|---|---|
| `opus` | 16000 | 24, 32, 48, 64 |
| `opus` | 24000 | 24, 32, 48, 64, 96 |
| `opus` | 48000 | 24, 32, 48, 64, 96, 128 |
| `aac` | 22050 | 48, 64, 96, 128 |
| `aac` | 24000 | 48, 64, 96, 128 |
| `aac` | 32000 | 48, 64, 96, 128, 160, 192 |
| `aac` | 44100 | 64, 96, 128, 160, 192, 256 |
| `aac` | 48000 | 64, 96, 128, 160, 192, 256 |
| `mp3` | 16000 | 48, 64, 96, 128, 160 |
| `mp3` | 22050 | 48, 64, 96, 128, 160 |
| `mp3` | 24000 | 48, 64, 96, 128, 160 |
| `mp3` | 32000 | 48, 64, 96, 128, 160, 192, 256, 320 |
| `mp3` | 44100 | 48, 64, 96, 128, 160, 192, 256, 320 |
| `mp3` | 48000 | 48, 64, 96, 128, 160, 192, 256, 320 |

`flac` and `pcm_s16le` take a `sample_rate` of 8000, 16000, 22050, 24000, 32000, 44100, 48000 or
96000 and no bit rate. Left out, it is the source's rate, at most 192000 (48000 when the source
states none).

- Anything else is `422 invalid_params` on the field (`format.bitrate_kbps`) with the allowed
  values in the message. So is a `preset` and a `format` together, or neither.
- **`channels` alone says how many channels a file has**, with a preset and with a format: `mono`
  and `split` write one, `keep` the source's, at most 2 for `opus`, `aac` and `mp3` (more are
  mixed down) and 8 for `flac` and `pcm_s16le`. There is no channel count in `format`. The job's
  `result.outputs[].channels` has the number.
- **Opus at 16000 or 24000** is encoded from audio at that rate. Every Opus file is decoded at
  48 kHz, so `result.outputs[].sample_rate` is 48000 all the same.
- **MP3** files carry the encoder's delay and padding in their header, so a player that reads it
  starts at the source's first sample. The encoder writes its own name and version into the file;
  it has no other tags.
- **AAC** files may be up to one frame (46 ms) longer than the audio: the last frame is full.
- **WAV** files take 346 MB per hour and channel at 48 kHz. Above 4 GB, where the size no longer fits
  in a WAV header, the file is written as RF64, which ffmpeg and most editors read. The operator's
  `MEDIA_MAX_OUTPUT_BYTES` (4 GiB by default) has to allow it.
- In the job, `request.conversion.preset` is `custom` and `request.conversion.format` is the format
  with its defaults. An unset `bitrate_kbps` of a lossy codec stays `null` there: it depends on the
  channels, and `result.outputs[]` has the number.

### Which presets this deployment can write

Added in 0.3.0. A preset needs an encoder and a container format (a muxer) in the media workers'
ffmpeg:

| Preset | Encoder | Muxer |
|---|---|---|
| `playback` | `libopus` | `webm`, or `ogg` with `container: ogg` |
| `playback-aac` | `aac` | `mp4` |
| `recognition`, `archive` | `flac` | `flac` |

Each media worker looks for them when it starts, and `GET /v1/capabilities` shows the result in
`conversion_presets` (for `playback`, in its default container):

```json
"conversion_presets": [
  {"name": "playback", "status": "unavailable"},
  {"name": "playback-aac", "status": "available"},
  {"name": "recognition", "status": "available"},
  {"name": "archive", "status": "available"}
]
```

| `status` | Meaning |
|---|---|
| `available` | Every running media worker that checked has the encoder and the muxer |
| `unavailable` | At least one running media worker lacks one of them (any worker may take the job). A request for the preset answers `422 preset_unavailable` with `details.preset`. `playback` is judged by the container the request names, so `container: ogg` may be accepted where WebM is not, and the other way round |
| `unknown` | No running media worker has checked (none runs, all run an older release, or the check failed). Requests are accepted and the job waits, as before |

Both fields are open strings: treat an unknown value as unknown.

Since 0.4.0 `conversion_formats` does the same for [your own formats](#a-format-of-your-own): one
entry per codec and container, with the table above and a `status`:

```json
"conversion_formats": [
  {"codec": "mp3", "container": "mp3", "status": "available", "default_sample_rate": 44100,
   "default_kbps_per_channel": 64,
   "sample_rates": [{"sample_rate": 16000, "bitrates_kbps": [48, 64, 96, 128, 160]}, "..."]}
]
```

MP3 needs the encoder `libmp3lame` and the muxer `mp3`, WAV `pcm_s16le` and `wav`; the others
need what their preset needs. A format is also `unavailable` while a media worker of a release before
0.4.0 runs. A request for it answers `422 preset_unavailable` with `details.preset: "custom"`,
`details.codec` and `details.container`.

## Options

| Field | Values | Default |
|---|---|---|
| `preset` | `playback`, `playback-aac`, `recognition`, `archive` | Required without a `format` |
| `format` | `{codec, container, sample_rate, bitrate_kbps}`, instead of `preset` (added in 0.4.0, see [A format of your own](#a-format-of-your-own)) | None |
| `container` | `webm`, `ogg`; `playback` only | `webm` for `playback` |
| `channels` | `mono`, `keep`, `split` | `keep` for `archive`, else `mono` |
| `loudness` | `none`, `speech`; playback presets and lossy formats only | `none` |
| `stream` | Which audio stream, from 0, counting audio streams only | 0 |
| `start_ms`, `end_ms` | A clip, in milliseconds of the source; `end_ms` at least 100 ms after `start_ms` | The whole stream |
| `priority` | 0 to 9, up to the tenant's maximum | 5 |
| `retention` | `{"source": "keep"}` or `{"source": "delete_on_success"}` | `keep` |
| `webhook_endpoint_id` | The webhook endpoint that receives this job's events (added in 0.3.0, see [Webhooks](webhooks.md#which-endpoint-gets-an-event)) | The tenant's default, else every subscribed endpoint |
| `client_ref`, `metadata` | Your own reference and JSON, returned unchanged | None |

- **`channels`:** `mono` mixes down to one channel. `keep` keeps the source's channels, at
  most 2 for the playback presets and lossy formats (more are mixed down to stereo, and the default
  bit rate doubles) and 8 for the archive and lossless formats; recognition audio is always mono. `split` writes one mono output per
  channel of the stream, in channel order, for two-channel call recordings where each side has
  its own channel (at most 8 channels; more fail the job with `too_many_channels`).
- **`loudness: speech`** normalises to about -16 LUFS (EBU R128, single pass, true peak
  -1.5 dBTP), so quiet and loud recordings play at a similar level. It is not offered for
  `recognition` (models are trained on unprocessed speech), `archive` or a lossless format (lossless
  means unchanged).
- **A clip** holds the source from `start_ms` to `end_ms`, with the silence of a gap that it starts or
  ends in. Past the end of the recording it ends with it. A clip that starts at or after the end
  fails the job with `clip_out_of_range`. The whole file must still be within the deployment's
  limits: a clip of a recording longer than `MEDIA_MAX_DURATION_SECS` fails with
  `duration_too_long`.

The request is checked when you send it. A combination the preset does not take (a `container`
for anything but `playback`, `loudness: speech` for `recognition` or `archive`,
`channels: keep` for `recognition`, a clip shorter than 100 ms) and unknown fields are refused
with `422 invalid_params`, naming the field. When the file was probed before (its `media` is
set, see `GET /v1/files/{id}`), a `stream` it does not have (field `stream`) and a `start_ms` at
or after its end (field `start_ms`) are refused the same way; otherwise the job fails with
`stream_not_found` or `clip_out_of_range`. The end is held against `start_ms` only for an
audio-only file whose duration is exact: the durations of AAC, MP3, MPEG-TS and AMR files are
estimates, and since 0.3.0 the API skips them as the media worker does.

## Verification

Before the job succeeds, every output is checked:

1. **Format.** A probe of the output shows exactly one stream, audio, with the output's codec,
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
5. **It is whole.** A file is given time for as much audio as its size can hold (see
   [below](#recordings-of-very-low-bit-rate)). An output that fills that time was cut there, and
   fails instead of losing the rest. A file whose exact length is more than that fails before
   anything is encoded.

The tolerance is 200 ms plus 0.5 % of the duration: encoders add or drop a few milliseconds at
the edges, and the loudness filter adds up to about 100 ms. An Ogg voice message (Opus) may end up
to 1.5 s before its stated length: when the sender leaves out packets in silence, the file does not
tell where its last second starts. The decode counts the samples the
output holds, not its timestamps.

### The source's timeline

A conversion, an [edit](edits.md#the-files-timeline) and a transcript read the timestamps of a file
by one rule, so a time means the same audio in all three:

- **No audio is dropped.** Every sample of the source is in the output, in order.
- **A gap becomes silence** of the same length: a recorder that paused, a sender that leaves out
  packets in silence, a damaged stream. So an output's declared length equals the audio it holds.
- **Jitter adds nothing.** Packets that arrive late, in bursts or after a stall, follow the audio
  before them. The silence written for the longest delay (more than 0.1 s) stays, once.
- **A clock that goes back by a second or more starts again**, and what follows counts on: files
  joined end to end, an encoder that restarted. The output is then longer than the header states,
  and the source's duration in the time map is the real one. Steps back of less than a second lose
  nothing either, but the next gap is that much shorter; several of them count together. When a
  clock only goes to and fro, the length of the audio itself counts, without silence. With a real
  gap as well, the gap cannot be told from the clock's jumps: a conversion or an edit fails with
  `media_check_failed`, a transcription has all the words and no gap.
- **In MPEG-TS a gap of more than 10 seconds is closed**: it is taken for a clock that started again.
- **A gap just where the audio changes its format is not seen** (parts joined in MPEG-TS or Ogg,
  with another sample rate or number of channels). A conversion or an edit fails with
  `media_check_failed`, and so does a clip that comes out shorter than the packets say. A
  transcription goes on: no word is lost, but the times after the gap are too early by its length.
- **A part that an edit list leaves out** (an MP4 or M4A trimmed without writing it anew) is not in
  the output.
- **Audio that starts after the picture is silent until then** (added in 0.4.0), so every output
  starts where a player does.

ffmpeg holds the silence of one gap in memory: a single gap of more than about 10 minutes
(stereo, sooner with more channels) may fail with `media_limit_exceeded` at the default
`MEDIA_TOOL_MEMORY_MB`.

A failed check fails the job with `media_check_failed` and keeps nothing: no output file, no
blob.

#### Where time 0 is

*Added in 0.4.0.*

Every transcript, conversion, clip and edit of a file counts from the moment a player shows as 0:

- **Time 0** is when the first picture or the first sound of the file is presented, whichever comes
  first. All audio streams and all real video streams count. A cover picture, thumbnails,
  subtitles, data and timecode tracks do not.
- **When the chosen audio stream starts later than that**, the time until its first sample is
  silence at the start of the output. It counts in the output's `duration_ms`, in usage and in the
  time map, whose `identity` stays `true`. A difference of up to 2 ms is a container's rounding and adds
  nothing.
- **Damaged audio at the start of a video is silent**: what follows it is where a player has it. Opus
  can be late by the few milliseconds that damaged packets play too long (20 ms in our tests), when
  the audio starts with the picture.
- **WMV and AVI are less exact.** The first packet of WMA gives no sound, so audio that starts with
  the picture can be up to 65 ms off. A clip of an AVI can be off by half an audio frame (12 ms for
  MP3).
- **A file with one audio stream and no video** starts at its first sample, whatever its first
  timestamp says.
- **The audio streams of one file share a clock.** Without a video, a second stream that starts 2
  seconds after the first has 2 seconds of silence at the start of its output.
- **A clip is that part of the whole output.** One that starts before the audio has the silence in
  between; one that lies wholly before it is silent, like a clip in a gap. `clip_out_of_range` is
  only for a clip that starts after the end.
- **A very long wait for the audio** is bounded like a gap: by the file's
  [size](#recordings-of-very-low-bit-rate) (`media_check_failed`), the memory of the tool
  (`media_limit_exceeded`) and the longest duration (`duration_too_long`).
- **When the start cannot be told**, because the packets of a stream carry no times, the job fails with
  `media_check_failed`, a transcription too.

An output has one audio stream, so converting or editing it again adds nothing.

### Recordings of very low bit rate

A few kilobytes can claim to last hours, so a file is believed to hold only as much audio as its
size allows at the lowest bit rate of a real recording:

| Audio | Lowest average bit rate |
|---|---|
| Opus, AMR, GSM, when the file states its length | 0.2 kbit/s |
| Opus, AMR, GSM, when it does not (AMR files, a WebM a browser records) | 2 kbit/s |
| MP3 | 8 kbit/s |
| Everything else | 16 kbit/s (the operator's `MEDIA_MIN_BITRATE_KBPS`) |

The rates for voice codecs are per channel when the stream has more than two. Voice messages of 5
to 12 kbit/s convert, also when the sender leaves out most packets in long silence. Below its bound
a file fails with `media_check_failed`, and the message names the bit rate; a file that states its
length fails right away. An edit follows the same rule. A transcription does too for the silence it
fills in, but a recording that really holds more audio than the bound lets expect is transcribed when
it has no gaps.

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
(not by a clip of a file whose duration was not exact), or by one that fails with `quota_exceeded`. Usage records count the audio of every
output, so a `split` of a one-hour stereo recording counts two hours. Since 0.3.0 that is the
decoded samples of the outputs, so silence filled into a gap is counted, but a gap no longer
counts beyond what the output holds.

## Errors

At submit: `404` (no such file of your tenant), `409` `file_not_ready`, `file_deleted`,
`file_failed`, `idempotency_key_reused`, `idempotency_key_in_progress`, `415` (not JSON),
`422` `invalid_params`, `priority_not_allowed`, `preset_unavailable` (added in 0.3.0); and the
tenant's limits, added in 0.3.0: `429` `queue_full`, `quota_exceeded`, `413` `too_large` (the
expected outputs do not fit in the storage quota, or a job larger than an audio quota; see [Rate limits and quotas](limits.md)).

A failed job's `error.code`:

| Code | Why |
|---|---|
| `unsupported_input` | The file could not be read as audio or video, or a tool crashed on it |
| `format_not_allowed` | A container that is never accepted (playlists, concat scripts, manifests) |
| `no_audio_stream`, `too_many_streams`, `duration_too_long`, `file_too_large` | What the media worker never processes |
| `stream_not_found` | The `stream` does not exist in the file |
| `clip_out_of_range` | `start_ms` is at or after the end of the recording |
| `too_many_channels` | `split` of a stream with more than 8 channels |
| `preset_unavailable` | Added in 0.3.0. The media worker that took the job has no encoder or no muxer for the preset |
| `media_limit_exceeded` | A time, CPU, memory or size limit of the deployment, including `MEDIA_MAX_OUTPUT_BYTES` for all outputs together |
| `quota_exceeded` | Added in 0.4.0. Once the input was probed, the expected outputs did not fit in the tenant's [storage quota](limits.md#admission-at-submit). Delete files, then retry the job |
| `media_check_failed` | An output did not pass its checks, or the file claims or holds more audio than its size lets expect ([bit rates](#recordings-of-very-low-bit-rate)) |
| `media_failed` | A tool was killed twice, or no attempt was left |
| `source_missing` | The input was deleted while the job ran |
| `invalid_request` | The stored request cannot be run by this worker (an older worker during an upgrade) |

None is retried automatically (`retryable: false`). The same request fails the same way again,
except `quota_exceeded` (once there is room), `media_failed` and `media_limit_exceeded` (on a less busy deployment, or after the
operator raised a limit). A deployment whose ffmpeg lacks a preset's encoder or muxer shows it in
`conversion_presets` and refuses the request at submit; before 0.3.0 such a job failed with
`unsupported_input`.

## Deleting

- **`DELETE /v1/jobs/{id}`** deletes the job and its outputs (they become `deleted`, their
  content is removed), never its input. A job that is still queued or running answers
  `409 job_active`; an output that another queued or running job reads answers
  `409 file_in_use`.
- **`DELETE /v1/files/{output}`** deletes one output and keeps the job.
- **Deleting the input** (`DELETE /v1/files/{input}`) deletes its conversions too: they hold the
  same audio, so a deleted recording leaves no copy behind (added in 0.2.0). An
  [edit's](edits.md) output holds other audio and stays. `retention.source: delete_on_success`
  deletes the input and its recognition audio, never a conversion.
- Every deletion writes a receipt, named in the `Deletion-Receipt` header of the `204`
  ([Deletion receipts](edits.md#deletion-receipts)).

## What's next

- [Following a job](polling.md)
- [Webhooks](webhooks.md)
- [Errors](errors.md)
- [The media sandbox](../security/media-sandbox.md): how ffmpeg runs
